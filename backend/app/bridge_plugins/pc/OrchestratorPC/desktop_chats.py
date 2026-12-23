"""One list of chats for Claude Desktop (its Code tab) and the page.

Desktop keeps a small file per chat that names an ordinary Claude Code
transcript, so a Desktop chat can be shown and continued from the page: this
sends the chats in the folders allowed here, and what is added to them. The
other way, Desktop itself takes a chat in through its claude://resume link.
Desktop's own files are only read, never written.
"""
import json
import os
import subprocess
import threading
import time
from pathlib import Path

from common import Config, ServerError, call

WINDOWS = os.name == "nt"
API = "/api/bridge/device/agent/desktop"
BATCH = 1024 * 1024
TEXT = 4000  # of one tool call or result; the page shows no more anyway
FIRST = 1500  # messages of a chat seen for the first time


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def desktop_dirs() -> list[Path]:
    """Claude Desktop's data folder; where it is depends on the build."""
    found = []
    if os.environ.get("APPDATA"):
        found.append(Path(os.environ["APPDATA"]) / "Claude")
    if os.environ.get("LOCALAPPDATA"):
        local = Path(os.environ["LOCALAPPDATA"])
        found += sorted(local.glob("Packages/*Claude*/LocalCache/Roaming/Claude")) + sorted(local.glob("Claude-Data/*"))
    return [d for d in found if d.is_dir()]


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text("utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def accounts() -> list[list[dict]]:
    """Desktop's chats, account by account."""
    out = []
    for folder in desktop_dirs():
        for org in folder.glob("claude-code-sessions/*/*"):
            found = [{**r, "account": org.parent.name} for f in org.glob("local_*.json") if (r := _json(f)).get("cliSessionId")]
            if found:
                out.append(found)
    return out


def current(every: list[list[dict]]) -> list[dict]:
    """The account Desktop is signed in to: the one used last. It shows no other's."""
    return max(every, key=lambda rs: max(max(r.get("lastActivityAt") or 0, r.get("lastFocusedAt") or 0) for r in rs))


def environments() -> list[dict]:
    """Desktop's environments on this PC, last used first: a name, the folder a
    chat starts in and the added ones. Not those on another machine (ssh, WSL)."""
    found = []
    for d in desktop_dirs():
        for account, kept in (_json(d / "ccd-session-presets.json").get("byAccount") or {}).items():
            for p in kept.get("presets") or []:
                target = p.get("target") or {}
                if target.get("kind") != "local" or target.get("wslDistro") or not target.get("cwd") or not p.get("id"):
                    continue
                folders = [f for f in dict.fromkeys([target["cwd"], *(target.get("additionalFolders") or [])]) if not is_drive(f)]
                if folders and folders[0] == target["cwd"]:
                    found.append({"name": p.get("name") or Path(folders[0]).name, "folders": folders, "desktop": p["id"],
                                  "account": account, "used": p.get("lastUsedAt") or 0})
    return sorted(found, key=lambda p: -p["used"])


def is_drive(folder: str) -> bool:
    return Path(folder).resolve() == Path(Path(folder).resolve().anchor)


def projects() -> list[dict]:
    """What Desktop works in: its environments, then the folders of chats that
    are in none of them. Last used first, only the account signed in there."""
    every = accounts()
    chats = current(every) if every else []
    found = [{k: p[k] for k in ("name", "folders", "desktop")} for p in environments()
             if (not chats or p["account"] == chats[0]["account"]) and Path(p["folders"][0]).is_dir()]
    known = {os.path.normcase(f) for p in found for f in p["folders"]}
    for r in sorted(chats, key=lambda r: -(r.get("lastActivityAt") or 0)):
        folder = str(r.get("cwd") or "")
        if folder and os.path.normcase(folder) not in known and Path(folder).is_dir() and not is_drive(folder):
            known.add(os.path.normcase(folder))
            found.append({"name": Path(folder).name, "folders": [folder]})
    return found


def follow(cfg: Config) -> None:
    """A project taken from a Desktop environment stays that environment: renamed
    there or given another folder, it is so here too. Deleted there, it stays."""
    if not any(p.get("desktop") for p in cfg.projects):
        return
    now = {p["desktop"]: {k: p[k] for k in ("name", "folders", "desktop")} for p in environments()}
    projects = [now.get(p.get("desktop"), p) for p in cfg.projects]
    if projects != cfg.projects:
        cfg.save(projects=projects)


def deleted_ids() -> set[str]:
    return {f.name.removeprefix("deleted_").removeprefix("local_").removesuffix(".json")
            for d in desktop_dirs() for f in d.glob("claude-code-sessions/*/*/deleted_*")}


def transcript(session_id: str) -> Path | None:
    return next(claude_home().glob(f"projects/*/{session_id}.jsonl"), None)


# --- Reading a transcript ----------------------------------------------------


def _cut(text: str) -> str:
    return text if len(text) <= TEXT else text[:TEXT] + f"\n… ({len(text) - TEXT} more chars)"


def _slim(block) -> dict | None:
    if not isinstance(block, dict):
        return None
    kind = block.get("type")
    if kind == "text":
        return {"type": "text", "text": str(block.get("text") or "")}
    if kind == "tool_use":
        given = block.get("input")
        text = json.dumps(given, ensure_ascii=False)
        return {"type": kind, "id": block.get("id"), "name": block.get("name"), "input": given if len(text) <= TEXT else _cut(text)}
    if kind == "tool_result":
        content = block.get("content")
        if isinstance(content, list):
            content = "\n".join(c.get("text", "") if c.get("type") == "text" else f"[{c.get('type')}]" for c in content if isinstance(c, dict))
        return {"type": kind, "tool_use_id": block.get("tool_use_id"), "is_error": bool(block.get("is_error")), "content": _cut(str(content or ""))}
    if kind in ("image", "document"):
        return {"type": "text", "text": f"[{kind}]"}
    return None


def read_entries(path: Path, start: int = 0) -> tuple[list[dict], int]:
    """The conversation from byte `start` on, without pictures, long outputs and
    Claude's own bookkeeping; and where the last whole line ends."""
    out = []
    with path.open("rb") as f:
        f.seek(start)
        for raw in f:
            if not raw.endswith(b"\n"):
                break  # being written right now
            start += len(raw)
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if (not isinstance(e, dict) or e.get("type") not in ("user", "assistant") or not e.get("timestamp")
                    or e.get("isSidechain") or e.get("isMeta") or e.get("isCompactSummary")):
                continue
            content = (e.get("message") or {}).get("content")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else [b for b in map(_slim, content or []) if b]
            if blocks:
                out.append({"ts": e["timestamp"], "type": e["type"], "content": blocks, **({"error": True} if e.get("isApiErrorMessage") else {})})
    return out, start


def tail(session_id: str) -> str:
    """Time of the last message: everything up to it is known to the page."""
    path = transcript(session_id)
    if not path:
        return ""
    # A transcript can be gigabytes: the end is enough, unless one line is longer.
    for start in (max(path.stat().st_size - 8 * 1024 * 1024, 0), 0):
        if entries := read_entries(path, start)[0]:
            return max(e["ts"] for e in entries)
    return ""


# --- Who holds a chat --------------------------------------------------------


def _process(pid: int) -> tuple[str, float] | None:
    """Name and start time (epoch s) of a live process."""
    if WINDOWS:
        script = (f'$p=Get-CimInstance Win32_Process -Filter "ProcessId={int(pid)}"; '
                  'if($p){"$($p.Name)|$(([DateTimeOffset]$p.CreationDate).ToUnixTimeMilliseconds())"}')
        args = ["powershell", "-NoProfile", "-NonInteractive", "-Command", script]
    else:
        args = ["ps", "-o", "stat=,etimes=,comm=", "-p", str(int(pid))]
    text = subprocess.run(args, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30).stdout.strip()
    if not text:
        return None
    if WINDOWS:
        name, ms = text.rsplit("|", 1)
        return name, int(ms) / 1000
    stat, age, name = text.split(maxsplit=2)
    return None if stat.startswith("Z") else (name, time.time() - int(age))


def _note(path: Path) -> dict:
    note = _json(path)
    if not note and path.exists():  # caught while being written
        time.sleep(0.2)
        note = _json(path)
    return note


def holders(session_id: str) -> list[dict]:
    """Live Claude processes on this chat, from the notes Claude Code keeps. A
    note may outlive its process and Windows reuses numbers, so the process must
    also be claude and as old as the note says."""
    found = []
    for path in claude_home().glob("sessions/*.json"):
        note = _note(path)
        pid, started = note.get("pid"), note.get("startedAt")
        if note.get("sessionId") != session_id or not isinstance(pid, int) or not isinstance(started, (int, float)):
            continue
        live = _process(pid)
        if live and live[0].lower().removesuffix(".exe") == "claude" and abs(live[1] - started / 1000) < 60:
            found.append(note)
    return found


def check_free(session_id: str) -> bool:
    """May the page go on with this chat now? True: yes, but Claude Desktop keeps
    an idle process on it that won't know what is added (the person is told).
    That process is not ended: Desktop starts it again at once, too early."""
    held = holders(session_id)
    if any(h.get("entrypoint") != "claude-desktop" for h in held):
        raise ValueError("This chat is open in a terminal or an editor on the PC. Close it there, then send the message again.")
    if any(h.get("status") != "idle" for h in held):
        raise ValueError("Claude Desktop is working in this chat right now. Wait until it finishes there, then send the message again.")
    return bool(held)


def desktop_running() -> bool:
    if not WINDOWS:
        return bool(os.environ.get("FAKE_DESKTOP"))
    # The command line is claude.exe too (product "Claude Code"), and owns a window when run in a console.
    script = "[bool](Get-Process claude -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 -and $_.Product -eq 'Claude' })"
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True,
                         stdin=subprocess.DEVNULL, timeout=30).stdout
    return out.strip() == "True"


def show_in_desktop(session_id: str) -> None:
    link = f"claude://resume?session={session_id}"
    if WINDOWS:
        os.startfile(link)
    else:
        with open(os.environ["FAKE_DESKTOP"], "a") as f:
            f.write(link + "\n")


# --- The exchange ------------------------------------------------------------


class DesktopChats:
    def __init__(self, cfg: Config, log):
        self.cfg, self.log = cfg, log
        self.read_to: dict[str, int] = {}  # session -> byte its transcript was sent up to
        self.seen: dict[str, str | None] = {}
        self.lock = threading.Lock()  # a turn's own lines must never be sent as news

    def sync(self, busy) -> None:
        """Compare lists, then send what is new; busy(): sessions the page runs now."""
        follow(self.cfg)
        every = accounts()
        if not every:
            return
        listed, hidden = [], 0
        for r in current(every):
            if r.get("isArchived"):
                continue
            folder = str(r.get("cwd") or "")
            if not folder or not self.cfg.allowed(folder):
                if folder and self.cfg.tasks.resolve() in Path(folder).resolve().parents:
                    continue  # an agent's code task, already on the page
                hidden += 1  # only the number leaves this PC
            elif transcript(r["cliSessionId"]):
                listed.append({"desktop_id": r["sessionId"], "session_id": r["cliSessionId"], "folder": folder,
                               **{k: r.get(k) for k in ("title", "model", "effort", "permissionMode")},
                               "updated_at": (r.get("lastActivityAt") or 0) / 1000})
        answer = call(self.cfg, "POST", API, {"chats": listed, "hidden": hidden, "folders": self.cfg.folders, "projects": self.cfg.projects})
        self.seen.update(answer["seen"])
        for session in answer["seen"]:
            with self.lock:
                if session not in busy():
                    self._send_new(session)
        known = {i for rs in every for r in rs for i in (r["cliSessionId"], r["sessionId"].removeprefix("local_"))} | deleted_ids()
        self._offer([s for s in answer["ours"] if s not in known and s not in busy()])

    def before_turn(self, session: str, seen: str | None) -> bool:
        """The page goes on with a chat; what was said in Desktop last comes to
        the page first. True if Desktop holds the chat (check_free)."""
        with self.lock:
            held = check_free(session)
            self.seen[session] = seen
            self._send_new(session)
            return held

    def _send_new(self, session: str) -> None:
        if not (path := transcript(session)):
            return
        since, start = self.seen[session], self.read_to.get(session, 0)
        size = path.stat().st_size
        if size == start:
            return
        entries, end = read_entries(path, start if start < size else 0)
        if since is None:  # made on the page before this existed: the page has it all
            entries = entries[-1:]
        else:
            entries = [e for e in entries if e["ts"] > since]
            if not since:
                entries = entries[-FIRST:]
        batch, bytes_ = [], 0
        for e in entries:
            if bytes_ > BATCH and e["ts"] != batch[-1]["ts"]:
                self._post(session, batch, since)
                batch, bytes_ = [], 0
            batch.append(e)
            bytes_ += len(json.dumps(e))
        if batch:
            self._post(session, batch, since)
        self.read_to[session] = end

    def _post(self, session: str, entries: list[dict], since) -> None:
        call(self.cfg, "POST", f"{API}/{session}", {"entries": [] if since is None else entries, "seen": max(e["ts"] for e in entries)})
        self.seen[session] = max(e["ts"] for e in entries)

    def _offer(self, sessions: list[str]) -> None:
        """Chats made on the page, into Desktop's list. Each is offered once: the
        link brings Desktop's window up, and the person may delete it there."""
        note = self.cfg.data / "desktop_offered.json"
        offered = _json(note).get("sessions") or []
        fresh = [s for s in sessions if s not in offered and transcript(s)]
        if fresh and desktop_running():
            note.write_text(json.dumps({"sessions": [*offered, fresh[0]]}), "utf-8")
            show_in_desktop(fresh[0])  # one at a time; the next with the next round
            self.log("A chat from the page was added to Claude Desktop")
