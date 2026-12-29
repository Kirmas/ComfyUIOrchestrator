"""Read local Antigravity Desktop projects and conversations.

Uses read-only SQLite access on `conversation_summaries.db` (plus
`annotations/*.pbtxt` for `archived`) to detect changes cheaply without
spawning `agy.exe`, and `agy acp --stdio --app-data-dir antigravity`
(`session/load`) to read message text on demand. Desktop files are never
edited manually, and tool calls/thoughts are skipped.
"""
import json
import os
import re
import sqlite3
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

import agy_pc
import desktop_chats
from common import Config, call

SKIP_ENV_PREFIXES = ("COMFY_", "ANTIGRAVITY_", "ORCHESTRATOR_")
MAX_INITIAL_MESSAGES = 100
DRIVE_URI_PATH_RE = re.compile(r"^/[A-Za-z]:")
ARCHIVED_RE = re.compile(r"\barchived\s*:\s*true\b")
NANO_FRAC_RE = re.compile(r"(\.\d{6})\d+")


def gemini_root() -> Path:
    return Path.home() / ".gemini"


def app_dir() -> Path:
    return gemini_root() / "antigravity"


def clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith(SKIP_ENV_PREFIXES)}


def uri_to_path(uri: str) -> str | None:
    if not isinstance(uri, str) or not uri:
        return None
    parsed = urlparse(uri)
    if parsed.scheme.lower() != "file":
        return None
    if parsed.netloc not in ("", "localhost"):
        return None
    path = unquote(parsed.path or "")
    if DRIVE_URI_PATH_RE.match(path):
        path = path[1:]
    if not path:
        return None
    return os.path.normpath(path)


def parse_ts(raw) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return 0.0
    text = raw.strip().replace("Z", "+00:00")
    if " " in text and "T" not in text:
        text = text.replace(" ", "T", 1)
    text = NANO_FRAC_RE.sub(r"\1", text)
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def is_archived(session_id: str) -> bool:
    path = app_dir() / "annotations" / f"{session_id}.pbtxt"
    try:
        text = path.read_text("utf-8", errors="replace")
    except OSError:
        return False
    return bool(ARCHIVED_RE.search(text))


def _canonical_match(cfg: Config, path: Path) -> str:
    norm = os.path.normcase(str(path.resolve()))
    for allowed in cfg.folders:
        try:
            if os.path.normcase(str(Path(allowed).resolve())) == norm:
                return allowed
        except OSError:
            continue
    return str(path.resolve())


def canonical_folder(cfg: Config, uris_json: str) -> str | None:
    if not uris_json or not isinstance(uris_json, str):
        return None
    try:
        uris = json.loads(uris_json)
    except ValueError:
        return None
    if not isinstance(uris, list):
        return None
    data_real = cfg.data.resolve()
    primary_roots = {
        os.path.normcase(str(Path(p["folders"][0]).resolve()))
        for p in cfg.projects
        if p.get("folders")
    }
    matches: list[tuple[bool, str]] = []
    for uri in uris:
        raw_path = uri_to_path(uri)
        if not raw_path:
            continue
        path = Path(raw_path)
        try:
            if not path.is_dir():
                continue
            resolved = path.resolve()
            if data_real in resolved.parents or resolved == data_real:
                continue
            if not cfg.allowed(resolved):
                continue
        except OSError:
            continue
        canon = _canonical_match(cfg, resolved)
        is_primary = os.path.normcase(str(resolved)) in primary_roots
        matches.append((is_primary, canon))
    if not matches:
        return None
    for is_primary, canon in matches:
        if is_primary:
            return canon
    return matches[0][1]


def summaries() -> list[dict]:
    db = app_dir() / "conversation_summaries.db"
    if not db.is_file():
        return []
    uri = db.resolve().as_uri() + "?mode=ro"
    con = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=2)
        rows = con.execute(
            """
            SELECT conversation_id, title, preview, step_count, last_modified_time,
                   workspace_uris, status, not_fully_idle
            FROM conversation_summaries
            WHERE app_data_dir = 'antigravity'
              AND (nesting_depth IS NULL OR nesting_depth = 0)
              AND (parent_conversation_id IS NULL OR parent_conversation_id = '')
              AND (killed IS NULL OR killed = 0)
            ORDER BY last_modified_time DESC
            """
        ).fetchall()
    except sqlite3.Error as exc:
        raise ValueError(f"Could not read Antigravity conversation summaries: {exc}") from exc
    finally:
        if con is not None:
            con.close()
    out = []
    for sid, title, preview, step_count, last_modified, workspace_uris, status, not_fully_idle in rows:
        updated_iso = str(last_modified or "")
        out.append({
            "session_id": str(sid),
            "title": str(title or ""),
            "preview": str(preview or ""),
            "step_count": int(step_count or 0),
            "updated_iso": updated_iso,
            "updated_at": parse_ts(updated_iso),
            "workspace_uris": str(workspace_uris or ""),
            "busy": (str(status or "") not in ("", "CASCADE_RUN_STATUS_IDLE")) or bool(not_fully_idle),
        })
    return out


def projects(cfg: Config) -> list[dict]:
    """Read Desktop projects from `~/.gemini/config/projects/*.json`."""
    proj_dir = gemini_root() / "config" / "projects"
    if not proj_dir.is_dir():
        return []
    data_real = cfg.data.resolve()
    found: list[dict] = []
    seen_roots: set[str] = set()
    for file in sorted(proj_dir.glob("*.json")):
        if file.name == "outside-of-project.json":
            continue
        data = desktop_chats._json(file)
        resources = (data.get("projectResources") or {}).get("resources") or []
        if not isinstance(resources, list):
            continue
        folders: list[str] = []
        for res in resources:
            if not isinstance(res, dict):
                continue
            uri = (res.get("gitFolder") or {}).get("folderUri") or (res.get("folder") or {}).get("folderUri")
            raw_path = uri_to_path(uri)
            if not raw_path:
                continue
            path = Path(raw_path)
            try:
                if not path.is_dir() or desktop_chats.is_drive(str(path)):
                    continue
                resolved = path.resolve()
                if data_real in resolved.parents or resolved == data_real:
                    continue
            except OSError:
                continue
            s = str(resolved)
            if s not in folders:
                folders.append(s)
        if not folders:
            continue
        key = os.path.normcase(folders[0])
        if key in seen_roots:
            continue
        seen_roots.add(key)
        name = str(data.get("name") or Path(folders[0]).name).strip() or Path(folders[0]).name
        found.append({"name": name, "folders": folders})
    return found


def collapse_updates(updates: list[dict], ts_iso: str) -> list[dict]:
    """Collapse ACP session/load notifications into clean user/assistant text entries.

    Skips thoughts and tool calls/results.
    """
    messages: list[tuple[str, str | None, str]] = []
    for upd in updates:
        if not isinstance(upd, dict):
            continue
        kind = upd.get("sessionUpdate")
        content = upd.get("content") or {}
        if not isinstance(content, dict) or content.get("type") != "text":
            continue
        text = content.get("text")
        if not isinstance(text, str) or not text:
            continue
        if kind == "user_message_chunk":
            role, msg_id = "user", None
        elif kind == "agent_message_chunk":
            role, msg_id = "assistant", upd.get("messageId")
        else:
            continue
        if messages and messages[-1][0] == role and (role == "user" or msg_id is None or messages[-1][1] in (None, msg_id)):
            prev_role, prev_id, prev_text = messages[-1]
            messages[-1] = (prev_role, prev_id or msg_id, prev_text + text)
        else:
            messages.append((role, msg_id, text))
    out = []
    for role, _, text in messages:
        if text.strip():
            out.append({"type": role, "ts": ts_iso, "content": [{"type": "text", "text": text}]})
    return out


def load_messages(cfg: Config, session_id: str, folder: str, ts_iso: str) -> list[dict]:
    """Read conversation messages via `agy acp --stdio --app-data-dir antigravity` session/load."""
    exe = agy_pc.executable(cfg)
    if not exe:
        raise ValueError("Antigravity CLI unavailable")
    cfg.data.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [exe, "acp", "--stdio", "--app-data-dir", "antigravity", "--log-file", str(cfg.data / "agy_sync.log")],
        cwd=folder,
        env=clean_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    timer = threading.Timer(30, proc.kill)
    timer.start()
    updates: list[dict] = []

    def send(obj: dict) -> None:
        proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        proc.stdin.flush()

    try:
        send({
            "jsonrpc": "2.0", "id": "init", "method": "initialize",
            "params": {"protocolVersion": 1, "clientCapabilities": {}, "clientInfo": {"name": "comfy_orchestrator", "version": "1"}},
        })
        stage = "init"
        for raw in proc.stdout:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("id") == "init" and stage == "init":
                if "error" in event:
                    raise ValueError(f"Antigravity initialize failed: {event['error']}")
                stage = "load"
                send({
                    "jsonrpc": "2.0", "id": "load", "method": "session/load",
                    "params": {"sessionId": session_id, "cwd": folder, "mcpServers": []},
                })
            elif event.get("method") == "session/update" and stage == "load":
                upd = (event.get("params") or {}).get("update")
                if isinstance(upd, dict):
                    updates.append(upd)
            elif event.get("id") == "load" and stage == "load":
                if "error" in event:
                    raise ValueError(f"Antigravity session/load failed: {event['error']}")
                return collapse_updates(updates, ts_iso or datetime.now(timezone.utc).isoformat())
        raise OSError(f"Antigravity closed during {stage}")
    finally:
        timer.cancel()
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        try:
            proc.stdout.close()
        except OSError:
            pass


class AgyChats:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.checked: dict[str, tuple[int, str, str]] = {}

    def sync(self, busy) -> None:
        listed = []
        meta_by_id: dict[str, dict] = {}
        for row in summaries():
            sid = row["session_id"]
            if is_archived(sid):
                continue
            folder = canonical_folder(self.cfg, row["workspace_uris"])
            if not folder:
                continue
            listed.append({
                "session_id": sid,
                "desktop_id": f"agy:{sid}",
                "folder": folder,
                "title": (row["title"] or row["preview"] or "Antigravity")[:200],
                "updated_at": row["updated_at"],
            })
            meta_by_id[sid] = {**row, "folder": folder}
        answer = call(self.cfg, "POST", desktop_chats.API, {"provider": "agy", "chats": listed})
        for sid, since in (answer.get("seen") or {}).items():
            row = meta_by_id.get(sid)
            if not row or row["busy"]:
                continue
            seen_str = since or ""
            stamp = (row["step_count"], row["updated_iso"], seen_str)
            if self.checked.get(sid) == stamp:
                continue
            with self.lock:
                if sid not in busy():
                    tail = self._send_new(sid, row["folder"], seen_str, row["updated_iso"])
                    if tail is not None:
                        self.checked[sid] = (row["step_count"], row["updated_iso"], tail)

    def before_turn(self, spec: dict) -> None:
        with self.lock:
            sid = spec["session_id"]
            current = next((r for r in summaries() if r["session_id"] == sid), None)
            if not current or is_archived(sid):
                raise ValueError("This Antigravity chat is no longer open on the PC.")
            folder = canonical_folder(self.cfg, current["workspace_uris"])
            if not folder or os.path.normcase(str(Path(folder).resolve())) != os.path.normcase(str(Path(spec["folder"]).resolve())):
                raise ValueError("This Antigravity chat is no longer in this project on the PC.")
            if current["busy"]:
                raise ValueError("Antigravity is working in this chat on the PC. Wait until it finishes.")
            self._send_new(sid, spec["folder"], spec.get("desktop_seen") or "", current["updated_iso"])

    def tail(self, session_id: str, folder: str) -> str:
        try:
            return str(len(load_messages(self.cfg, session_id, folder, "")))
        except (OSError, ValueError):
            return ""

    def _send_new(self, session_id: str, folder: str, since: str | None, ts_iso: str) -> str | None:
        ts = ts_iso or datetime.now(timezone.utc).isoformat()
        entries = load_messages(self.cfg, session_id, folder, ts)
        total = len(entries)
        after = since or ""
        if after:
            if not after.isdigit():
                return after
            start = int(after)
            if start >= total:
                return after
            pending = entries[start:]
        else:
            pending = entries[-MAX_INITIAL_MESSAGES:]
        tail = str(total)
        if not pending and after:
            return after
        call(self.cfg, "POST", f"{desktop_chats.API}/{session_id}", {
            "provider": "agy",
            "after": after,
            "seen": tail,
            "entries": pending,
        })
        return tail
