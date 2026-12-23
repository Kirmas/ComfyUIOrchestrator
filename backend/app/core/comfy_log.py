"""Our own running copy of each ComfyUI's console log, and what it says about
whether that ComfyUI is alive, busy or silent.

ComfyUI keeps only its last 300 log entries in memory and serves them at
`/internal/logs/raw`. We poll that and keep more, on disk, so what it printed
just before a crash is still readable after it went down. That route is
ComfyUI's *internal* API: if an update removes it, only the text disappears --
the state below still comes from `/prompt` (queue) and `/system_stats`.

"Silent since" is measured on OUR clock (when we last saw the log move): the
entries carry the PC's local time without a timezone, so they can't be compared
with ours.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from sqlalchemy import select

from app.core.comfyui_backend import ComfyUIBackend
from app.core.logging_setup import log_file_path
from app.db.base import async_session_maker
from app.db.models import Backend, BackendKind

logger = logging.getLogger(__name__)

KEEP_LINES = 3000
SILENT_AFTER_S = 120
IDLE_POLL_S = 15
WATCHED_POLL_S = 3
WATCHED_FOR_S = 30
VRAM_NOISE = 64 * 2**20

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PROGRESS = re.compile(r"(\d+)%\|.*?\|\s*(\d+)/(\d+)\s*\[([\d:]+)<([\d:?]+)(?:,\s*([^,\]]+))?")
_ERROR = re.compile(r"\[(ERROR|CRITICAL)\]|^Traceback |^\w*(Error|Exception)\b|!!! Exception")
_WARNING = re.compile(r"\[WARNING\]")


def parse_progress(text: str) -> dict | None:
    m = _PROGRESS.search(text)
    if not m:
        return None
    return {
        "percent": int(m[1]), "step": int(m[2]), "max": int(m[3]),
        "elapsed": m[4], "remaining": None if "?" in m[5] else m[5],
        "rate": None if not m[6] or "?" in m[6] else m[6].strip(),
    }


def split_entry(entry: dict) -> list[dict]:
    """One raw ComfyUI entry -> the lines worth showing. A tqdm bar redraws
    itself with a carriage return, so only its last state counts."""
    lines = []
    for part in _ANSI.sub("", entry.get("m") or "").split("\n"):
        text = part.rstrip("\r").rsplit("\r", 1)[-1].rstrip()
        if not text:
            continue
        progress = parse_progress(text)
        level = "error" if _ERROR.search(text) else "warning" if _WARNING.search(text) else "info"
        lines.append({"t": entry.get("t") or "", "text": text, "level": level, "progress": progress})
    return lines


def new_entries(entries: list[dict], last: tuple[str, str] | None) -> list[dict]:
    """The part of ComfyUI's ring buffer we haven't stored yet."""
    if last is None:
        return entries
    for i in range(len(entries) - 1, -1, -1):
        if (entries[i].get("t"), entries[i].get("m")) == last:
            return entries[i + 1:]
    # Not there any more: the buffer wrapped, ComfyUI restarted, or the last
    # entry was rewritten in place. Timestamps are ISO, so they compare as text.
    return [e for e in entries if (e.get("t") or "") > last[0]]


@dataclass
class ComfyLog:
    backend_id: str
    path: Path
    lines: deque = field(default_factory=lambda: deque(maxlen=KEEP_LINES))
    last: tuple[str, str] | None = None
    alive: bool = False
    checked_at: float = 0
    queue: int = 0
    vram_total: int = 0
    vram_free: int = 0
    log_available: bool = True
    # It takes connections but answers nothing: running, and stuck in something.
    blocked: bool = False
    # time.time() of the last sign of life while something is queued
    moved_at: float = field(default_factory=time.time)
    vram_moved_at: float = 0

    def load(self) -> None:
        if not self.path.exists():
            return
        for raw in self.path.read_text(errors="replace").splitlines():
            try:
                self._push(json.loads(raw))
            except (ValueError, KeyError):
                continue  # a half-written last line after a kill
        marker = self.path.with_suffix(".last")
        if marker.exists():
            try:
                self.last = tuple(json.loads(marker.read_text()))
            except ValueError:
                pass

    def _push(self, line: dict) -> None:
        if line["progress"] and self.lines and self.lines[-1]["progress"]:
            self.lines[-1] = line
        else:
            self.lines.append(line)

    def add(self, entries: list[dict]) -> bool:
        fresh = new_entries(entries, self.last)
        if not fresh:
            return False
        self.last = (fresh[-1].get("t") or "", fresh[-1].get("m") or "")
        for entry in fresh:
            for line in split_entry(entry):
                self._push(line)
        self._save()
        return True

    def _save(self) -> None:
        # Rewritten whole (a few hundred KB at most, only when something was
        # printed): an append log would keep every redraw of a progress bar.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in self.lines))
        tmp.replace(self.path)
        self.path.with_suffix(".last").write_text(json.dumps(self.last, ensure_ascii=False))

    def status(self) -> dict:
        now = time.time()
        silent_s = max(0, int(now - self.moved_at))
        if not self.checked_at:
            state = "unknown"
        elif not self.alive:
            state = "down"
        elif not self.queue and not self.blocked:
            state = "idle"
        elif silent_s >= SILENT_AFTER_S:
            state = "silent"
        else:
            state = "working"
        last = self.lines[-1] if self.lines else None
        busy = state in ("working", "silent")
        return {
            "state": state,
            "queue": self.queue,
            "blocked": self.blocked,
            "silent_s": silent_s if busy else 0,
            "vram_total": self.vram_total,
            "vram_free": self.vram_free,
            # During a silent stretch this is the one other hint of life.
            "vram_moved_s": int(now - self.vram_moved_at) if busy and self.vram_moved_at else None,
            "progress": last["progress"] if busy and last else None,
            "last_line": last["text"] if last else None,
            "log_available": self.log_available,
        }


_logs: dict[str, ComfyLog] = {}
_watched_until = 0.0
_wake = asyncio.Event()


def watch() -> None:
    """Someone is looking: poll fast for a while."""
    global _watched_until
    if time.time() > _watched_until:
        _wake.set()
    _watched_until = time.time() + WATCHED_FOR_S


def get_log(backend_id: uuid.UUID | str) -> ComfyLog:
    key = str(backend_id)
    if key not in _logs:
        _logs[key] = ComfyLog(key, log_file_path().parent / "comfy" / f"{key}.jsonl")
        _logs[key].load()
    return _logs[key]


async def poll_backend(backend_id: str, base_url: str) -> None:
    state = get_log(backend_id)
    had_queue = state.queue
    try:
        async with httpx.AsyncClient(base_url=ComfyUIBackend(base_url).base_url, timeout=8) as client:
            queue, stats, raw = await asyncio.gather(
                client.get("/prompt"), client.get("/system_stats"), client.get("/internal/logs/raw"),
            )
        queue.raise_for_status()
        stats.raise_for_status()
        state.queue = int(queue.json()["exec_info"]["queue_remaining"])
        device = (stats.json().get("devices") or [{}])[0]
    except httpx.ReadTimeout:
        # It took the connection but doesn't answer: the process is there and
        # blocked (loading a model does this for seconds at a time). Not down,
        # and not idle either; the silence is counted from the first miss
        # unless it was already silent with work queued.
        now = time.time()
        if not state.blocked and not (state.alive and state.queue):
            state.moved_at = now
        state.alive = state.blocked = True
        state.checked_at = now
        return
    except Exception:  # noqa: BLE001 -- off, asleep or mid-restart all read as "down"
        state.alive = state.blocked = False
        state.checked_at = time.time()
        return
    now = time.time()
    came_back = not state.alive
    state.alive, state.blocked = True, False
    state.checked_at = now
    state.vram_total = int(device.get("vram_total") or 0)
    free = int(device.get("vram_free") or 0)
    if abs(free - state.vram_free) > VRAM_NOISE:
        state.vram_moved_at = now
        state.vram_free = free
    moved = False
    state.log_available = raw.status_code == 200
    if state.log_available:
        try:
            moved = state.add(raw.json().get("entries") or [])
        except ValueError:
            state.log_available = False
    # Silence only means something while it has work, so it is counted from the
    # moment the work arrived (or finished one item and took the next).
    if moved or came_back or not state.queue or had_queue != state.queue:
        state.moved_at = now


async def comfy_log_loop() -> None:
    while True:
        try:
            async with async_session_maker() as db:
                rows = (await db.execute(
                    select(Backend.id, Backend.base_url).where(
                        Backend.kind == BackendKind.comfyui, Backend.is_active.is_(True))
                )).all()
            await asyncio.gather(*(poll_backend(str(i), url) for i, url in rows if url))
        except Exception:
            logger.exception("comfy log poll failed")
        _wake.clear()
        delay = WATCHED_POLL_S if time.time() < _watched_until else IDLE_POLL_S
        try:
            await asyncio.wait_for(_wake.wait(), delay)
        except asyncio.TimeoutError:
            pass
