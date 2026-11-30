"""Our own "compact": a digest of a chat's transcript, built by the runner.

The CLIs keep the whole conversation themselves (pictures included, as base64
on every request), so once it outgrows the model API's request limit -- Gemini
side: "message size ... exceeds 30.000MB" -- even the CLI's own `/compact`
fails, because it has to send that same history. This works from the runner's
`events.jsonl` instead: text only, pictures dropped, old messages cut short,
the recent ones nearly whole. The caller then starts a *fresh* CLI session and
puts the digest in front of the next message.
"""
from __future__ import annotations

import re

# Recent messages are kept nearly whole, older ones shrink to a line.
RECENT_MESSAGES = 8
RECENT_CHARS = 1800
OLD_CHARS = 220
FIRST_CHARS = 1500  # the opening task usually says what the chat is for
MAX_DIGEST_CHARS = 24_000

# The provider's own refusal for an oversized request (code 400 FAILED_PRECONDITION).
TOO_BIG_RE = re.compile(r"message size.*exceeds|request (?:is )?too large|payload too large", re.I)


def is_too_big_error(text: str) -> bool:
    return bool(TOO_BIG_RE.search(text or ""))


def _cut(text: str, limit: int) -> str:
    text = " ".join((text or "").split()) if limit <= OLD_CHARS else (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


def build_digest(events: list[dict], drop_last_user: bool = False) -> str:
    """Text digest of a transcript. Empty string if there was nothing said.

    `drop_last_user`: the message being (re)sent is already the last one and goes
    after the digest itself, so it must not appear in it twice."""
    messages: list[tuple[str, str]] = []  # (who, text)
    media: list[str] = []
    tools = 0
    pictures = 0
    for e in events:
        t = e.get("type")
        if t == "user" and e.get("text") and e.get("origin") != "system":
            messages.append(("Person", e["text"]))
            pictures += len(e.get("images") or [])
        elif t == "text" and e.get("text") and e.get("origin") != "system":
            messages.append(("Agent", e["text"]))
        elif t == "tool_use":
            tools += 1
        elif t == "media" and e.get("asset_id"):
            media.append(f"{e.get('name') or 'asset'} (asset_id={e['asset_id']})" + (f" -- {e['caption']}" if e.get("caption") else ""))
        elif t == "image":
            pictures += len(e.get("images") or [])
    if drop_last_user:
        for i in range(len(messages) - 1, -1, -1):
            if messages[i][0] == "Person":
                del messages[i]
                break
    if not messages:
        return ""

    lines = []
    recent_from = max(1, len(messages) - RECENT_MESSAGES)
    for i, (who, text) in enumerate(messages):
        if i == 0:
            lines.append(f"{who} (first message): {_cut(text, FIRST_CHARS)}")
        elif i >= recent_from:
            lines.append(f"{who}: {_cut(text, RECENT_CHARS)}")
        else:
            lines.append(f"{who}: {_cut(text, OLD_CHARS)}")
    # Oldest middle lines go first if the whole thing is still too long.
    while sum(len(x) for x in lines) > MAX_DIGEST_CHARS and len(lines) > RECENT_MESSAGES + 1:
        del lines[1]

    out = [
        "[Runner: this chat's earlier history was trimmed to fit the model's request size limit. "
        "What follows is a text digest of it -- pictures and tool output are NOT included "
        f"({pictures} picture(s) and {tools} tool call(s) omitted). Nothing the person says "
        "below is new; carry on from the last message. Re-open any asset by its id if you "
        "need to see it again.]",
        "",
        *lines,
    ]
    if media:
        out += ["", "Assets shown to the person earlier in this chat (most recent last):", *[f"- {m}" for m in media[-15:]]]
    return "\n".join(out)
