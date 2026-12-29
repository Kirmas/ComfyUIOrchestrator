"""Read local Codex projects and conversations using its own history API.

Both clients resume the same thread. Only the text of messages in locally
approved folders goes to the page. Never copy the profile or edit its DB.
"""
import json
import os
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import codex_pc
import desktop_chats
from common import Config, call


@contextmanager
def history(cfg: Config):
    """One short-lived CLI for a comparison. No model request."""
    exe = codex_pc.executable(cfg)
    if not exe:
        raise ValueError("Codex CLI unavailable")
    proc = subprocess.Popen([exe, "app-server", "--stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)

    def send(message):
        proc.stdin.write((json.dumps(message) + "\n").encode())
        proc.stdin.flush()

    def read(method, **params):
        timer = threading.Timer(20, proc.kill)
        timer.start()
        try:
            send({"id": method, "method": method, "params": params})
            for line in proc.stdout:
                event = json.loads(line)
                if event.get("id") == method:
                    if "error" in event:
                        raise ValueError(f"Codex could not read {method}: {event['error'].get('message')}")
                    return event["result"]
            raise OSError(f"Codex closed during {method}")
        finally:
            timer.cancel()

    try:
        read("initialize", clientInfo={"name": "comfy_orchestrator", "version": "1"}, capabilities={"experimentalApi": True})
        send({"method": "initialized"})
        yield read
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


def pages(read, method, **params):
    cursor = None
    while True:
        page = read(method, **params, cursor=cursor)
        yield from page["data"]
        if not page.get("nextCursor") or page["nextCursor"] == cursor:
            return
        cursor = page["nextCursor"]


def threads(read, **filters):
    for t in pages(read, "thread/list", currentAccountOnly=True, archived=False, limit=100,
                   sortKey="updated_at", useStateDbOnly=True, **filters):
        if t.get("cwd") and not t.get("parentThreadId") and not t.get("ephemeral"):
            yield t


def projects(cfg: Config) -> list[dict]:
    """Offer saved local workspaces and folders of existing chats at setup."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    state = desktop_chats._json(home / ".codex-global-state.json")
    roots = state.get("electron-saved-workspace-roots") or []
    names = state.get("electron-workspace-root-labels") or {}
    folders = [f for f in roots if isinstance(f, str)]
    try:
        with history(cfg) as read:
            folders.extend(t["cwd"] for t in threads(read))
    except (OSError, ValueError) as exc:
        print(f"Could not list Codex chats: {exc}")
    found = []
    for folder in dict.fromkeys(folders):
        path = Path(folder)
        if (not path.is_absolute() or not path.is_dir() or desktop_chats.is_drive(folder)
                or cfg.data in path.resolve().parents or any(root == path or root in path.parents for root in found)):
            continue
        found.append(path)
    return [{"name": names.get(str(p)) or p.name, "folders": [str(p)]} for p in found]


def messages(turn: dict) -> list[dict]:
    """Never forward Codex's hidden instructions, reasoning or tool payloads."""
    result = []
    for item in turn.get("items", []):
        if item.get("type") == "userMessage":
            role, when = "user", turn.get("startedAt")
            text = "\n".join(c["text"] for c in item.get("content", []) if c.get("type") == "text")
        elif item.get("type") == "agentMessage":
            role, when = "assistant", turn.get("completedAt")
            text = item.get("text") or ""
        else:
            continue
        if text.strip():
            result.append({"type": role, "ts": datetime.fromtimestamp(when or 0, timezone.utc).isoformat(),
                           "content": [{"type": "text", "text": text}]})
    return result


class CodexChats:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.checked = {}

    def sync(self, busy) -> None:
        with history(self.cfg) as read:
            listed, updated = [], {}
            for t in threads(read):
                folder, session = t["cwd"], t["id"]
                if not self.cfg.allowed(folder) or self.cfg.data in Path(folder).resolve().parents:
                    continue
                listed.append({"session_id": session, "desktop_id": f"codex:{session}", "folder": folder,
                               "title": (t.get("name") or t.get("preview") or "Codex")[:200],
                               "model": t.get("model"), "effort": t.get("reasoningEffort"), "updated_at": t["updatedAt"]})
                updated[session] = t["updatedAt"]
            answer = call(self.cfg, "POST", desktop_chats.API, {"provider": "codex", "chats": listed})
            for session, since in answer["seen"].items():
                if session not in updated or self.checked.get(session) == (updated[session], since):
                    continue
                with self.lock:
                    if session not in busy():
                        tail = self._send_new(read, session, since)
                        if tail:
                            self.checked[session] = (updated[session], tail)

    def before_turn(self, spec: dict) -> None:
        with self.lock, history(self.cfg) as read:
            session = spec["session_id"]
            current = next(threads(read, includedThreadIds=[session]), None)
            if not current or current["id"] != session or Path(current["cwd"]).resolve() != Path(spec["folder"]).resolve():
                raise ValueError("This Codex chat is no longer in this project or account on the PC.")
            if (current.get("status") or {}).get("type") == "active" or self._send_new(read, session, spec.get("desktop_seen")) is None:
                raise ValueError("Codex is working in this chat on the PC. Wait until it finishes.")

    def _send_new(self, read, session: str, since: str | None) -> str | None:
        pending = []
        for turn in pages(read, "thread/turns/list", threadId=session, itemsView="full", sortDirection="desc", limit=20):
            if turn["status"] == "inProgress":
                return None
            if turn["id"] == since:
                break
            pending.append(turn)
            if len(pending) >= 100:
                break
        if not pending:
            return since or ""
        entries = [e for turn in reversed(pending) for e in messages(turn)]
        tail = pending[0]["id"]
        call(self.cfg, "POST", f"{desktop_chats.API}/{session}", {
            "provider": "codex", "after": since, "seen": tail, "entries": entries,
        })
        return tail
