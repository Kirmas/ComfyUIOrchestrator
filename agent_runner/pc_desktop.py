"""Chats shared with Claude Desktop on the person's PC. The companion there
(desktop_chats.py) sends the list and the new messages; a Desktop chat is then
an ordinary `pc` chat with the same Claude session, so either side goes on.

chat.meta: `desktop_id` it is in Desktop's list; `desktop_seen` the time of the
last transcript message the page has (absent: made here before this existed);
`desktop_archived` it was put away there, not here.
"""
import json
import re
from datetime import datetime

from providers import snippet

# What Claude Code itself writes into the person's messages.
NOISE = re.compile(r"<(system-reminder|local-command-[a-z]+|command-[a-z]+|task-notification)>.*?</\1>", re.S)


def when(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def to_events(entries: list[dict]) -> list[dict]:
    out = []
    for e in entries:
        base = {"ts": when(e["ts"]), "from_desktop": True}
        said = []
        for c in e["content"]:
            if c["type"] == "text":
                if e["type"] == "user":
                    said.append(c["text"])
                elif c["text"].strip():
                    out.append({**base, "type": "error" if e.get("error") else "text", "text": c["text"]})
            elif c["type"] == "tool_use":
                out.append({**base, "type": "tool_use", "id": c.get("id"), "name": c.get("name"), "input": snippet(c.get("input"))})
            elif c["type"] == "tool_result":
                out.append({**base, "type": "tool_result", "tool_use_id": c.get("tool_use_id"), "is_error": bool(c.get("is_error")),
                            "content": snippet(c.get("content") or "")})
        if text := NOISE.sub("", "\n".join(said)).strip():
            out.append({**base, "type": "user", "text": text})
    return out


class Forgotten:
    """Desktop chats the person deleted on the page: they must not come back."""

    def __init__(self, path):
        self.path = path

    def all(self) -> set[str]:
        return set(json.loads(self.path.read_text())) if self.path.exists() else set()

    def add(self, desktop_id: str) -> None:
        self.path.write_text(json.dumps(sorted(self.all() | {desktop_id})))
