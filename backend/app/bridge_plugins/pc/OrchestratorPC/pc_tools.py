"""Local PC tools for Claude and Codex, served over MCP on stdin/stdout.

    pc_tools.py <data folder> <chat id> <working folder>
"""
import base64
import hashlib
import io
import json
import sys
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Config, ServerError, call, upload  # noqa: E402

CFG = Config(Path(sys.argv[1]))
CHAT, FOLDER = sys.argv[2], Path(sys.argv[3])
API = f"/api/bridge/device/agent/chats/{CHAT}"
INBOX = CFG.inbox / CHAT
MAX_FILE = 500 * 1024 * 1024
# A build's own output, never source (the runner refuses these too).
SKIP_DIRS = {"Binaries", "Intermediate", "Saved", "DerivedDataCache", "__pycache__", ".git", "node_modules", ".vs", ".venv"}


def text(value: str) -> list:
    return [{"type": "text", "text": value}]


def send_file(path: str, caption: str = "") -> list:
    p = Path(path) if Path(path).is_absolute() else FOLDER / path
    if not CFG.allowed(p, (FOLDER, INBOX)):
        raise ValueError(f"{p} is outside the folders allowed on this PC. Copy it into {FOLDER} first if the person wants it sent.")
    if not p.is_file():
        raise ValueError(f"{p} is not a file. Zip a folder first.")
    if p.stat().st_size > MAX_FILE:
        raise ValueError(f"{p.name} is over {MAX_FILE >> 20} MB")
    sent = upload(CFG, f"{API}/send", p.name, p.read_bytes(), {"caption": caption})
    return text(f"Sent {p.name}; asset_id {sent['asset_id']}" + ("" if sent["shown"] else " (stored, but not shown in the chat)"))


def get_asset(asset_id: str) -> list:
    data, headers = call(CFG, "GET", f"{API}/assets/{asset_id}", raw=True, timeout=600)
    name = headers.get_filename() or f"{asset_id}.bin"
    INBOX.mkdir(parents=True, exist_ok=True)
    target = INBOX / "".join("_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in name)
    target.write_bytes(data)
    return text(f"Saved to {target} ({len(data)} bytes)")


def screenshot(window: str = "") -> list:
    if sys.platform != "win32":
        raise ValueError("Screenshots work only on Windows")
    import win_capture

    # Claude already asks via its permission prompt. Codex delegates this
    # decision to the page even when it reviews shell commands automatically.
    if sys.argv[4:] == ["codex"]:
        call(CFG, "POST", f"{API}/screenshot-approval", {"window": window}, timeout=630)
    png = win_capture.capture(window or None, max_side=1600)
    INBOX.mkdir(parents=True, exist_ok=True)
    target = INBOX / f"screenshot_{time.strftime('%H%M%S')}.png"
    target.write_bytes(png)
    return [{"type": "image", "data": base64.b64encode(png).decode(), "mimeType": "image/png"},
            *text(f"Saved to {target}; the person sees it only after send_file. Open windows: " + "; ".join(win_capture.window_titles()))]


def return_code(report: str) -> list:
    note = FOLDER / "sent.json"
    if FOLDER.resolve().parent != CFG.tasks.resolve() or not note.is_file():
        raise ValueError("This chat is not a code task; use send_file to hand something over.")
    base, src = json.loads(note.read_text("utf-8"))["files"], FOLDER / "src"
    now = {}
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        if p.is_file() and not p.is_symlink() and not set(rel.parts[:-1]) & SKIP_DIRS:
            now[rel.as_posix()] = p
    changed = [n for n, p in now.items() if hashlib.sha256(p.read_bytes()).hexdigest() != base.get(n)]
    deleted = [n for n in base if n not in now]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for n in changed:
            zf.writestr(n, now[n].read_bytes())
    res = call(CFG, "POST", f"{API}/result", {"zip": base64.b64encode(buf.getvalue()).decode(), "deleted": deleted, "report": report}, timeout=300)
    where = "The agent that asked has it." if res["delivered"] else "It is stored with this chat."
    return text(f"Returned {len(changed)} changed and {len(deleted)} deleted files: {', '.join(changed + deleted) or 'none'}. {where}")


TOOLS = {
    "send_file": (send_file, "Send a file from this PC to the orchestrator and show it to the person in this chat "
                  "(pictures and videos appear right there). Returns the asset_id.",
                  {"path": "The file: absolute, or relative to the working folder", "caption": "A line shown with it"}, ["path"]),
    "get_asset": (get_asset, "Download an orchestrator asset onto this PC. Returns the path.", {"asset_id": "The asset's id"}, ["asset_id"]),
    "screenshot": (screenshot, "Look at this PC's screen or at one window, even a covered one. Also lists the open windows.",
                   {"window": "Part of the window's title, e.g. 'Unreal Editor'; empty = the whole screen"}, []),
    "return_code": (return_code, "Finish a code task: send the changed files in src/ back to the agent that gave it, with a report.",
                    {"report": "What was changed, how it was built and checked, what is still open"}, ["report"]),
}


def answer(msg: dict) -> dict | None:
    method, params = msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "pc", "version": "1.0.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": n, "description": d, "inputSchema": {
            "type": "object", "properties": {k: {"type": "string", "description": v} for k, v in props.items()}, "required": req}}
            for n, (_, d, props, req) in TOOLS.items()]}
    if method == "tools/call":
        try:
            return {"content": TOOLS[params["name"]][0](**(params.get("arguments") or {}))}
        except (ServerError, OSError, ValueError, TypeError, KeyError, zipfile.BadZipFile) as exc:
            return {"content": text(f"{type(exc).__name__}: {exc}"), "isError": True}
    return None


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if "id" not in msg or "method" not in msg:
            continue
        result = answer(msg)
        body = {"result": result} if result is not None else {"error": {"code": -32601, "message": "Unknown method"}}
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], **body}), flush=True)


if __name__ == "__main__":
    main()
