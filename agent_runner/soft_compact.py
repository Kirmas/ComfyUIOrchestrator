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


def _collect_transcript(
    events: list[dict], drop_last_user: bool = False
) -> tuple[list[tuple[str, str]], list[str], int, int]:
    messages: list[tuple[str, str]] = []  # (who, text)
    media: list[str] = []
    tools = 0
    pictures = 0
    for e in events:
        t = e.get("type")
        if t == "user" and e.get("text"):
            origin = e.get("origin")
            if origin == "system" and 'finish_task(task_id="' not in e["text"]:
                continue
            if origin in ("agent", "other_agent", "handoff"):
                who = "Other agent"
            elif origin == "system":
                who = "System"
            else:
                who = "Person"
            messages.append((who, e["text"]))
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
            if messages[i][0] != "Agent":
                del messages[i]
                break
    return messages, media, tools, pictures


def _format_digest(
    messages: list[tuple[str, str]],
    media: list[str],
    header: str,
) -> str:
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

    out = [header, "", *lines]
    if media:
        out += ["", "Assets shown to the person earlier in this chat (most recent last):", *[f"- {m}" for m in media[-15:]]]
    return "\n".join(out)


def build_digest(events: list[dict], drop_last_user: bool = False) -> str:
    """Text digest of a transcript. Empty string if there was nothing said.

    `drop_last_user`: the message being (re)sent is already the last one and goes
    after the digest itself, so it must not appear in it twice."""
    messages, media, tools, pictures = _collect_transcript(events, drop_last_user=drop_last_user)
    if not messages:
        return ""
    header = (
        "[Runner: this chat's earlier history was trimmed to fit the model's request size limit. "
        "What follows is a text digest of it -- pictures and tool output are NOT included "
        f"({pictures} picture(s) and {tools} tool call(s) omitted). Nothing the person says "
        "below is new; carry on from the last message. Re-open any asset by its id if you "
        "need to see it again.]"
    )
    return _format_digest(messages, media, header)


def extract_unfinished_turn(events: list[dict]) -> dict | None:
    """Return details about the last user turn if it ended in an error or never completed."""
    last_user_idx = -1
    for i in range(len(events) - 1, -1, -1):
        e = events[i]
        if e.get("type") == "user" and e.get("origin") != "system":
            last_user_idx = i
            break
    if last_user_idx < 0:
        return None
    tail = events[last_user_idx + 1:]
    has_ok_result = any(
        e.get("type") == "result" and not e.get("is_error") and e.get("subtype") != "failed"
        for e in tail
    )
    errors = [e.get("text") for e in tail if e.get("type") == "error" and e.get("text")]
    if has_ok_result and not errors:
        return None

    results_by_id: dict[str, tuple[bool, str]] = {}
    for e in tail:
        if e.get("type") == "tool_result" and e.get("tool_use_id"):
            results_by_id[e["tool_use_id"]] = (bool(e.get("is_error")), str(e.get("content") or ""))

    tools = []
    for e in tail:
        if e.get("type") == "tool_use":
            tid = e.get("id")
            res = results_by_id.get(tid) if tid else None
            tools.append({
                "name": e.get("name") or "tool",
                "input": _cut(str(e.get("input") or ""), 240),
                "result": None if res is None else (("ERROR: " if res[0] else "") + _cut(res[1], 240)),
            })

    u = events[last_user_idx]
    return {
        "text": (u.get("text") or "").strip(),
        "images": list(u.get("images") or []),
        "error": errors[-1] if errors else None,
        "tools": tools[-5:],
    }


def build_transfer_digest(
    events: list[dict],
    from_label: str,
    git_status: str = "",
) -> tuple[str, dict | None]:
    """Build a digest for manually transferring a chat to another provider.

    Returns (digest_text, unfinished_turn_info). If there is no transcript at all,
    digest_text is empty.
    """
    unfinished = extract_unfinished_turn(events)
    messages, media, tools, pictures = _collect_transcript(events, drop_last_user=bool(unfinished))
    if not messages and not unfinished:
        return "", None

    header = (
        f"[Runner: this chat was manually transferred from {from_label} so you can continue the work. "
        "What follows is a text digest of the previous conversation -- pictures and full tool outputs "
        f"from earlier turns are NOT included ({pictures} picture(s) and {tools} tool call(s) total). "
        "Re-open any asset by its id if you need to see it again.]"
    )
    parts = [_format_digest(messages, media, header)] if messages else [header]

    if unfinished:
        block = ["", "--- Last unfinished turn (where the previous agent stopped) ---"]
        if unfinished["text"]:
            block.append(f"Last user request: {_cut(unfinished['text'], 2500)}")
        if unfinished["images"]:
            block.append(f"Attached image(s) from that request: {', '.join(unfinished['images'])}")
        if unfinished["error"]:
            block.append(f"Error / interruption: {unfinished['error']}")
        if unfinished["tools"]:
            block.append("Recent tool calls in that turn:")
            for tc in unfinished["tools"]:
                res_str = tc["result"] if tc["result"] is not None else "no result (interrupted before completion)"
                block.append(f"- {tc['name']}({tc['input']}) -> {res_str}")
        parts.append("\n".join(block))

    if git_status.strip():
        git_lines = git_status.strip().splitlines()
        shown = git_lines[:40]
        if len(git_lines) > 40:
            shown.append(f"... ({len(git_lines) - 40} more)")
        parts.append("\nWorking tree status (git status -s) at transfer time:\n" + "\n".join(shown))

    return "\n".join(parts), unfinished
