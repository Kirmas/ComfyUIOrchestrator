#!/usr/bin/env python3
"""Give a code task to Claude or Codex on the person's PC (for the dev agent here).

    scripts/pc_task.py --dir backend/app/bridge_plugins/unreal/OrchestratorBridge --brief brief.md
    scripts/pc_task.py --list
    scripts/pc_task.py --chat <id> --dir ... --brief ...     next round, same chat and folder there

Only --dir travels: a snapshot, no repository. The agent there changes it, builds
and checks it on the real thing, and the changed files come back as a message in
YOUR chat, with the path they were saved to and whether anything changed here
meanwhile. Nothing is applied by itself. The person sees the task as a "PC" chat
and answers its Allow / Deny questions there.

Only the requesting chat's own provider can take the task.
Choose the Claude model for the task (--model; both names always mean the newest one):
    sonnet  simple and clear: install or update a plugin, collect logs, build
            and report, a small edit already spelled out in the brief
    opus    hard or unclear: C++ / Unreal compile errors, hunting a bug, design,
            anything where a wrong guess costs the person's time
Omitted model and effort are inherited from your chat on every round.

Uses ORCH_API_URL, ORCH_API_TOKEN and ORCH_CHAT_ID, which the runner sets in a
dev chat.
"""
import argparse
import base64
import io
import json
import os
import sys
import zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent_runner"))
from pc_link import SKIP_DIRS  # noqa: E402


def call(method: str, path: str, body: dict | None = None):
    req = Request(os.environ["ORCH_API_URL"] + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                  headers={"Authorization": f"Bearer {os.environ['ORCH_API_TOKEN']}", "Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=120) as r:
            return json.loads(r.read())
    except HTTPError as exc:
        sys.exit(f"{exc.code}: {exc.read().decode()}")


def pack(root: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root)
            if p.is_file() and not p.is_symlink() and not set(rel.parts[:-1]) & SKIP_DIRS:
                zf.write(p, rel.as_posix())
    return buf.getvalue()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="connected PCs")
    ap.add_argument("--dir", type=Path, help="the folder to send")
    ap.add_argument("--brief", type=Path, help="a text file saying what to do and how to check it")
    ap.add_argument("--name", help="the task's name = its folder on the PC (default: the folder's name)")
    ap.add_argument("--chat", help="an earlier task's chat id: another round of it")
    ap.add_argument("--pc", help="which PC (id from --list), if several are connected")
    ap.add_argument("--model", help="model id for the selected agent")
    ap.add_argument("--effort", help="default: as in your chat, or the model's own if --model is given")
    a = ap.parse_args()
    if a.list:
        for c in call("GET", "/api/bridge/clients"):
            if c["app"] == "pc":
                print(c["id"], c["name"], ", ".join(c.get("providers", ["claude"])) or c.get("problem") or "not ready")
        return
    if not a.dir or not a.brief:
        ap.error("--dir and --brief are required")
    if not os.environ.get("ORCH_CHAT_ID"):
        ap.error("run this command from an Orchestrator agent chat")
    root = a.dir.resolve()
    chat = call("POST", "/api/agent-chats/pc-tasks", {
        "pc_client_id": a.pc, "chat_id": a.chat, "from_chat": os.environ.get("ORCH_CHAT_ID"), "name": a.name or root.name,
        "root": str(root), "brief": a.brief.read_text("utf-8"), "zip": base64.b64encode(pack(root)).decode(),
        "model": a.model, "effort": a.effort})
    print(f"Task given: PC chat {chat['id']} ({chat['title']}), {chat['provider']} model {chat['requested_model']}. The result comes as a message in this chat; end your turn, don't wait.")


if __name__ == "__main__":
    main()
