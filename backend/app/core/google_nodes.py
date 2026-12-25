"""Google Gemini API as native grid nodes (image / video / music / speech).

Same shape as the Tripo nodes: one native node type per capability, a price
estimate shown on the Generate button, and a locally kept prepaid balance.
Google has no API that reports the remaining balance of an AI Studio prepay
account, so the balance is "what the person typed in last time + monthly
Google AI Pro credit since then - what this app spent since then" -- the
person corrects it from AI Studio's billing page whenever they look.

The API key is the one stored on the `api_provider` Backend row (Settings ->
Backends), so there is still exactly one place to put a key.
"""
import asyncio
import base64
import calendar
import io
import json
import os
import re
import struct
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select

from app.config import BASE_DIR
from app.core.job_backend import AssetRef
from app.core.native_backend import NativeBackend

PREFIX = "native.google_"
API_BASE = "https://generativelanguage.googleapis.com"
ENDPOINT = f"{API_BASE}/v1beta/models/{{model}}:generateContent"
INTERACTIONS_ENDPOINT = f"{API_BASE}/v1beta/interactions"
FILES_UPLOAD_ENDPOINT = f"{API_BASE}/upload/v1beta/files"
FILE_POLL_INTERVAL = 5.0
FILE_POLL_TIMEOUT = 300.0
BILLING_URL = "https://aistudio.google.com/billing"
LEDGER = BASE_DIR / ".google-account.json"
_lock = asyncio.Lock()

VIDEO_IMAGE_SLOTS = tuple(f"image_{i}" for i in range(1, 7))
VIDEO_VIDEO_SLOTS = tuple(f"video_{i}" for i in range(1, 4))

IMAGE_MODELS = ["gemini-nano-banana-3", "gemini-nano-banana-2.1", "gemini-3.1-flash-image",
                "gemini-3-pro-image", "gemini-3.1-flash-lite-image", "gemini-2.5-flash-image"]
VIDEO_MODELS = ["gemini-omni-1.2-flash"]
MUSIC_MODELS = ["lyria-4", "lyria-3.5", "lyria-3-clip-preview"]
SPEECH_MODELS = ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"]
VOICES = ["Kore", "Puck", "Zephyr", "Charon", "Fenrir", "Aoede", "Leda", "Orus", "Achernar"]

# $ per 1M output (image) tokens, $ per 1M input tokens.
IMAGE_RATES = {
    "gemini-nano-banana-3": (30, 1.5), "gemini-nano-banana-2.1": (30, 1.5),
    "gemini-3.1-flash-image": (60, 0.5), "gemini-3-pro-image": (120, 2.0),
    "gemini-3.1-flash-lite-image": (30, 0.25), "gemini-2.5-flash-image": (30, 0.3),
}
IMAGE_TOKENS = {"1K": 1120, "2K": 1680, "4K": 3780, "8K": 11340}
VIDEO_PER_SECOND = {"360p": 0.023, "720p": 0.07, "1080p": 0.14, "4k": 0.28}
MUSIC_PER_REQUEST = {"lyria-4": 0.10, "lyria-3.5": 0.08, "lyria-3-clip-preview": 0.04}
BATCH_PRICE = 0.5  # Google bills Batch API requests at half the standard rate
TTS_OUT_PER_M = 9.0
TTS_TOKENS_PER_SECOND = 25

OPS = {"image": "Google · Image", "video": "Google · Video", "music": "Google · Music", "speech": "Google · Speech"}


def _enum(name, label, options, default=None):
    return {"name": name, "type": "enum", "label": label, "options": options, "default": default or options[0]}


def fields(op: str) -> list[dict]:
    prompt = {"name": "prompt", "type": "text", "label": "Prompt", "default": ""}
    if op == "image":
        return [prompt,
                *[{"name": f"image_{i}", "type": "image", "label": f"Reference {i}", "required": False} for i in range(1, 5)],
                _enum("model", "Model", IMAGE_MODELS),
                _enum("aspect_ratio", "Aspect ratio", ["Auto", "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"]),
                _enum("image_size", "Size", ["1K", "2K", "4K", "8K"]),
                {"name": "batch", "type": "bool", "label": "Batch: half price, result within 24 h", "default": False}]
    if op == "video":
        return [prompt,
                *[{"name": name, "type": "image", "label": f"Image {i}", "required": False} for i, name in enumerate(VIDEO_IMAGE_SLOTS, 1)],
                *[{"name": name, "type": "video", "label": f"Video {i}", "required": False} for i, name in enumerate(VIDEO_VIDEO_SLOTS, 1)],
                _enum("model", "Model", VIDEO_MODELS),
                _enum("aspect_ratio", "Aspect ratio", ["16:9", "9:16"]),
                _enum("resolution", "Resolution", ["720p", "360p", "1080p", "4k"]),
                {"name": "duration", "type": "int", "label": "Seconds", "default": 5, "min": 3, "max": 15}]
    if op == "music":
        return [prompt, {"name": "image", "type": "image", "label": "Mood image", "required": False},
                _enum("model", "Model", MUSIC_MODELS)]
    if op == "speech":
        return [{"name": "prompt", "type": "text", "label": "Text to speak", "default": ""},
                {"name": "style", "type": "text", "label": "Delivery style", "default": "", "optional": True, "multiline": False},
                _enum("model", "Model", SPEECH_MODELS), _enum("voice", "Voice", VOICES)]
    raise ValueError("Unknown Google operation")


def prompt_instruction(op: str) -> str:
    if op == "video":
        return (
            "Paid Google Gemini API call (gemini-omni-1.2-flash, prepaid balance; run only when the person asked). "
            "Filled inputs are sent in order: image_1..image_6, then video_1..video_3, then prompt; empty slots are "
            "omitted and prompt alone works. Do not set video_config.task. "
            "In prompt, refer to images and videos in natural language by their order or visual content "
            "(e.g. 'use the first image as the starting frame', 'the character from the second image', 'extend this video'). "
            "Do NOT use deprecated control tags (<FIRST_FRAME>, <LAST_FRAME>, <IMAGE_REF_0>, <VIDEO_REF_0>). "
            "Official limits: output 3-15s (whole seconds), 360p/720p/1080p/4k, 16:9 or 9:16 with native audio. "
            "Reference images: up to 6 across all durations (up to 3 per character, max 2 characters; supported for "
            "new generation, editing, and extension). First+last frame interpolation supports 3-10s only. "
            "Reference videos: up to 3 (max 3s each) for 3-10s outputs, or 1 (max 3s) for 11-15s outputs; "
            "reference videos are for new generation only and their audio is ignored. "
            "Uploaded video for editing: up to 15s; video extension uses the last 10s as context and adds 3-10s per "
            "turn up to 30s total (editing/extending uploaded videos is unavailable in EEA/CH/UK). "
            "Multi-video reasoning and audio inputs are unsupported."
        )
    return ("A paid Google Gemini API call (prepaid balance). `prompt` says what to make; optional image "
            "slots are references. Run it only when the person asked for it.")


def _params(op: str, values: dict) -> dict:
    out = {f["name"]: f["default"] for f in fields(op) if "default" in f}
    out.update({k: v for k, v in (values or {}).items() if v is not None})
    return out


def estimate(op: str, values: dict) -> float:
    """Approximate $ for one run, from Google's published prices."""
    p = _params(op, values)
    if op == "image":
        out_rate, _ = IMAGE_RATES.get(p["model"], (60, 1))
        size = "1K" if p["model"] == "gemini-3.1-flash-lite-image" else p["image_size"]
        return round(IMAGE_TOKENS.get(size, 1120) * out_rate / 1e6 * (BATCH_PRICE if p.get("batch") else 1), 4)
    if op == "video":
        return round(VIDEO_PER_SECOND.get(p["resolution"], 0.07) * int(p["duration"]), 4)
    if op == "music":
        return MUSIC_PER_REQUEST.get(p["model"], 0.10)
    if op == "speech":
        seconds = max(1, len(str(p.get("prompt") or "")) / 15)
        return round(seconds * TTS_TOKENS_PER_SECOND * TTS_OUT_PER_M / 1e6, 4)
    raise ValueError("Unknown Google operation")


def prompt_instruction(op: str) -> str:
    if op == "video":
        return (
            "Paid Google Gemini API call (gemini-omni-1.2-flash, prepaid balance; run only when the person asked). "
            "Filled inputs are sent in order: image_1..image_6, then video_1..video_3, then prompt; empty slots are "
            "omitted and prompt alone works. Do not set video_config.task. "
            "In prompt, refer to images and videos in natural language by their order or visual content "
            "(e.g. 'use the first image as the starting frame', 'the character from the second image', 'extend this video'). "
            "Do NOT use deprecated control tags (<FIRST_FRAME>, <LAST_FRAME>, <IMAGE_REF_0>, <VIDEO_REF_0>). "
            "Official limits: output 3-15s (whole seconds), 360p/720p/1080p/4k, 16:9 or 9:16 with native audio. "
            "Reference images: up to 6 across all durations (up to 3 per character, max 2 characters; supported for "
            "new generation, editing, and extension). First+last frame interpolation supports 3-10s only. "
            "Reference videos: up to 3 (max 3s each) for 3-10s outputs, or 1 (max 3s) for 11-15s outputs; "
            "reference videos are for new generation only and their audio is ignored. "
            "Uploaded video for editing: up to 15s; video extension uses the last 10s as context and adds 3-10s per "
            "turn up to 30s total (editing/extending uploaded videos is unavailable in EEA/CH/UK). "
            "Multi-video reasoning and audio inputs are unsupported."
        )
    return ("A paid Google Gemini API call (prepaid balance). `prompt` says what to make; optional image "
            "slots are references. Run it only when the person asked for it.")


def _actual(op: str, model: str, usage: dict | None, fallback: float) -> float:
    if not usage:
        return fallback
    if op == "image" and model in IMAGE_RATES:
        out_rate, in_rate = IMAGE_RATES[model]
        return round(usage.get("candidatesTokenCount", 0) * out_rate / 1e6 + usage.get("promptTokenCount", 0) * in_rate / 1e6, 4)
    if op == "speech":
        return round(usage.get("candidatesTokenCount", 0) * TTS_OUT_PER_M / 1e6 + usage.get("promptTokenCount", 0) * 0.5 / 1e6, 5)
    return fallback


# ---------- prepaid balance ledger ----------

def _load() -> dict:
    try:
        return json.loads(LEDGER.read_text())
    except FileNotFoundError:
        return {}


def _save(data: dict) -> None:
    with tempfile.NamedTemporaryFile("w", dir=LEDGER.parent, delete=False) as out:
        json.dump(data, out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, LEDGER)


def _resets_between(start: float, end: float, day: int) -> int:
    """How many monthly credit days (at `day`, UTC) fall in (start, end]."""
    s = datetime.fromtimestamp(start, timezone.utc)
    e = datetime.fromtimestamp(end, timezone.utc)
    count, y, m = 0, s.year, s.month
    while (y, m) <= (e.year, e.month):
        at = datetime(y, m, min(day, calendar.monthrange(y, m)[1]), tzinfo=timezone.utc)
        if s < at <= e:
            count += 1
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return count


def status() -> dict:
    data = _load()
    spends = data.get("spends", [])
    now = time.time()
    day_ago, month_ago = now - 86400, now - 30 * 86400
    out = {"billing_url": BILLING_URL, "configured": "balance" in data,
           "monthly_credit": data.get("monthly_credit", 10.0), "reset_day": data.get("reset_day", 1),
           "spent_24h": round(sum(s["usd"] for s in spends if s["t"] >= day_ago), 4),
           "spent_30d": round(sum(s["usd"] for s in spends if s["t"] >= month_ago), 4),
           "recent": spends[-10:][::-1]}
    if "balance" in data:
        since = data["set_at"]
        credit = out["monthly_credit"] * _resets_between(since, now, out["reset_day"])
        spent = sum(s["usd"] for s in spends if s["t"] >= since)
        out.update(balance=round(data["balance"] + credit - spent, 4), set_at=since)
    return out


def configure(balance: float | None, monthly_credit: float, reset_day: int) -> dict:
    data = _load()
    data.update(monthly_credit=monthly_credit, reset_day=reset_day)
    if balance is not None:
        data.update(balance=balance, set_at=time.time())
    _save(data)
    return status()


async def record_spend(op: str, model: str, usd: float) -> None:
    async with _lock:
        data = _load()
        spends = data.setdefault("spends", [])
        spends.append({"t": time.time(), "op": op, "model": model, "usd": usd})
        data["spends"] = spends[-2000:]
        _save(data)


# ---------- calling Gemini ----------

def _mime(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _video_mime(data: bytes) -> str:
    if len(data) >= 12 and data[4:8] == b"ftyp":
        if data[8:12] == b"qt  ":
            return "video/mov"
        return "video/mp4"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    if data[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return "video/avi"
    if data[:3] == b"FLV":
        return "video/x-flv"
    if data[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return "video/mpeg"
    return "video/mp4"


def _format_error_obj(err: Any) -> str:
    if isinstance(err, dict):
        msg = err.get("message")
        if msg and not err.get("details"):
            return str(msg)
        if msg:
            return f"{msg}\n{json.dumps(err, ensure_ascii=False)}"
        return json.dumps(err, ensure_ascii=False)
    return str(err)


def _raise_for_google_error(resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and "error" in body:
        msg = _format_error_obj(body["error"])
    elif body is not None:
        msg = json.dumps(body, ensure_ascii=False)
    else:
        msg = resp.text.strip()
    raise RuntimeError(f"Google API {resp.status_code}: {msg}" if msg else f"Google API {resp.status_code}")


def _wav(pcm: bytes, rate: int = 24000) -> bytes:
    header = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    return header + b"data" + struct.pack("<I", len(pcm)) + pcm


async def api_key() -> str:
    from app.db.base import async_session_maker
    from app.db.models import Backend, BackendKind
    async with async_session_maker() as db:
        row = (await db.execute(select(Backend).where(
            Backend.kind == BackendKind.api_provider, Backend.is_active.is_(True), Backend.api_key.is_not(None)))).scalars().first()
    if row is None or not row.api_key:
        raise RuntimeError("No Google API key: add an api_provider backend with the key in Settings")
    return row.api_key


def _kind(mime: str) -> str:
    return mime.split("/", 1)[0] if mime.split("/", 1)[0] in ("image", "video", "audio") else "file"


def build_request(op: str, p: dict, inputs: dict[str, Any]) -> dict:
    """The generateContent body -- the same for a direct call and a batch line."""
    prompt = str(p.get("prompt") or "").strip()
    parts: list[dict] = []
    if op == "speech" and p.get("style"):
        parts.append({"text": f"Say in this style: {p['style']}\n\n{prompt}"})
    else:
        parts.append({"text": prompt})
    for name, value in inputs.items():
        if isinstance(value, (bytes, bytearray)):
            parts.append({"inlineData": {"mimeType": _mime(value), "data": base64.b64encode(value).decode()}})
    config: dict[str, Any] = {}
    if op == "image":
        model = p.get("model", "")
        img: dict[str, Any] = {}
        if model == "gemini-3.1-flash-lite-image":
            img["imageSize"] = "1K"
        elif model != "gemini-2.5-flash-image" and p.get("image_size"):
            img["imageSize"] = p["image_size"]
        if p.get("aspect_ratio") and p["aspect_ratio"] != "Auto":
            img["aspectRatio"] = p["aspect_ratio"]
        config = {"responseModalities": ["TEXT", "IMAGE"]}
        if img:
            config["imageConfig"] = img
    elif op == "video":
        config = {"responseModalities": ["VIDEO"], "videoConfig": {
            "aspectRatio": p["aspect_ratio"], "resolution": p["resolution"], "durationSeconds": int(p["duration"])}}
    elif op == "music":
        config = {"responseModalities": ["AUDIO"]}
    elif op == "speech":
        config = {"responseModalities": ["AUDIO"],
                  "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": p["voice"]}}}}
    return {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}


async def read_response(client: httpx.AsyncClient, key: str, data: dict, model: str, op: str) -> list[AssetRef]:
    """The media of one generateContent response; raises when there is none."""
    assets: list[AssetRef] = []
    for cand in data.get("candidates", []):
        for part in cand.get("content", {}).get("parts", []):
            inline = part.get("inlineData") or part.get("inline_data")
            uri = (part.get("fileData") or part.get("file_data") or {})
            if inline:
                raw, mime = base64.b64decode(inline["data"]), inline.get("mimeType") or inline.get("mime_type") or "application/octet-stream"
            elif uri.get("fileUri") or uri.get("file_uri"):
                dl = await client.get(uri.get("fileUri") or uri.get("file_uri"), headers={"x-goog-api-key": key},
                                      follow_redirects=True)
                dl.raise_for_status()
                raw, mime = dl.content, uri.get("mimeType") or dl.headers.get("content-type", "video/mp4")
            else:
                continue
            if mime.startswith(("audio/L16", "audio/pcm")):
                rate = 24000
                if "rate=" in mime:
                    rate = int(mime.split("rate=")[1].split(";")[0])
                raw, mime = _wav(raw, rate), "audio/wav"
            mime = mime.split(";")[0]
            assets.append(AssetRef(data=raw, mime_type=mime, kind=_kind(mime),
                                   meta={"google_model": model, "google_op": op}))
    if not assets:
        reason = (data.get("candidates") or [{}])[0].get("finishReason") or data.get("promptFeedback", {}).get("blockReason")
        raise RuntimeError(f"Google returned no media ({reason or 'no reason given'})")
    return assets


def tag_cost(assets: list[AssetRef], usd: float) -> None:
    """What the run really cost, for the chat allowance (core/google_budget.py)."""
    assets[0].meta["google_usd"] = usd


def build_video_request(p: dict, inputs: dict[str, Any], uploaded_videos: list[tuple[str, str]]) -> dict:
    """The Interactions API body for gemini-omni-1.2-flash (no video_config.task)."""
    prompt = str(p.get("prompt") or "").strip()
    content: list[dict[str, Any]] = []
    for name in VIDEO_IMAGE_SLOTS:
        value = inputs.get(name)
        if isinstance(value, (bytes, bytearray)) and len(value) > 0:
            raw = bytes(value)
            content.append({"type": "image", "data": base64.b64encode(raw).decode(), "mime_type": _mime(raw)})
    for uri, mime in uploaded_videos:
        content.append({"type": "video", "uri": uri, "mime_type": mime})
    content.append({"type": "text", "text": prompt})
    return {
        "model": p["model"],
        "input": content,
        "response_format": {
            "type": "video",
            "aspect_ratio": p["aspect_ratio"],
            "resolution": p["resolution"],
            "duration": f"{int(p['duration'])}s",
            "delivery": "uri",
        },
    }


async def _wait_for_file_active(
    client: httpx.AsyncClient,
    key: str,
    file_obj_or_name: dict[str, Any] | str,
    *,
    label: str,
) -> dict[str, Any]:
    deadline = time.monotonic() + FILE_POLL_TIMEOUT
    if isinstance(file_obj_or_name, str):
        name = file_obj_or_name
        file_obj: dict[str, Any] | None = None
    else:
        file_obj = file_obj_or_name
        name = str(file_obj.get("name") or "")
    if not name:
        raise RuntimeError(f"Google Files API did not return a file name for {label}: {json.dumps(file_obj, ensure_ascii=False)}")

    while True:
        if file_obj is not None:
            state = file_obj.get("state")
            if state == "ACTIVE":
                return file_obj
            if state == "FAILED":
                err = file_obj.get("error")
                detail = _format_error_obj(err) if err else json.dumps(file_obj, ensure_ascii=False)
                raise RuntimeError(f"Google file processing failed for {label}: {detail}")
            if state not in ("PROCESSING", None, ""):
                raise RuntimeError(f"Google file {label} entered unexpected state {state!r}: {json.dumps(file_obj, ensure_ascii=False)}")
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Google file {label} did not become ACTIVE within {FILE_POLL_TIMEOUT:.0f}s (last state: {state})")
            await asyncio.sleep(FILE_POLL_INTERVAL)
        resp = await client.get(f"{API_BASE}/v1beta/{name}", headers={"x-goog-api-key": key})
        _raise_for_google_error(resp)
        body = resp.json()
        file_obj = body.get("file", body) if isinstance(body, dict) else {}


async def _upload_file_and_wait(
    client: httpx.AsyncClient,
    key: str,
    data: bytes,
    mime_type: str,
    display_name: str,
) -> dict[str, Any]:
    start = await client.post(
        FILES_UPLOAD_ENDPOINT,
        headers={
            "x-goog-api-key": key,
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(len(data)),
            "X-Goog-Upload-Header-Content-Type": mime_type,
        },
        json={"file": {"display_name": display_name}},
    )
    _raise_for_google_error(start)
    upload_url = start.headers.get("x-goog-upload-url")
    if not upload_url:
        raise RuntimeError(f"Google Files API did not return x-goog-upload-url for {display_name}")
    done = await client.post(
        upload_url,
        headers={
            "x-goog-api-key": key,
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
        },
        content=data,
    )
    _raise_for_google_error(done)
    body = done.json()
    file_obj = body.get("file", body) if isinstance(body, dict) else {}
    return await _wait_for_file_active(client, key, file_obj, label=display_name)


async def read_video_response(client: httpx.AsyncClient, key: str, data: dict, model: str) -> list[AssetRef]:
    """The video media of one Interactions API response; raises with full details when missing."""
    if data.get("status") == "failed" or data.get("error"):
        err = data.get("error")
        msg = _format_error_obj(err) if err else json.dumps(data, ensure_ascii=False)
        raise RuntimeError(f"Google video generation failed: {msg}")

    video_blocks: list[dict[str, Any]] = []
    text_blocks: list[str] = []
    for step in data.get("steps") or []:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        for block in step.get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "video":
                video_blocks.append(block)
            elif btype == "text" and block.get("text"):
                text_blocks.append(str(block["text"]))

    if not video_blocks:
        for block in data.get("outputs") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "video":
                video_blocks.append(block)
            elif btype == "text" and block.get("text"):
                text_blocks.append(str(block["text"]))

    if not video_blocks and isinstance(data.get("output_video"), dict):
        video_blocks.append(data["output_video"])

    assets: list[AssetRef] = []
    for block in video_blocks:
        if block.get("data"):
            raw = base64.b64decode(block["data"])
            mime = block.get("mime_type") or block.get("mimeType") or _video_mime(raw)
        elif block.get("uri"):
            uri = str(block["uri"])
            match = re.search(r"files/([^/:?]+)", uri)
            if match:
                file_id = match.group(1)
                await _wait_for_file_active(client, key, f"files/{file_id}", label=f"files/{file_id}")
                download_url = (
                    uri
                    if uri.startswith(("http://", "https://")) and ":download" in uri
                    else f"{API_BASE}/v1beta/files/{file_id}:download?alt=media"
                )
            else:
                download_url = uri
            dl = await client.get(download_url, headers={"x-goog-api-key": key}, follow_redirects=True)
            _raise_for_google_error(dl)
            raw = dl.content
            mime = block.get("mime_type") or block.get("mimeType") or dl.headers.get("content-type") or _video_mime(raw)
        else:
            continue
        mime = mime.split(";")[0].strip()
        assets.append(AssetRef(data=raw, mime_type=mime, kind=_kind(mime),
                               meta={"google_model": model, "google_op": "video"}))

    if not assets:
        details = "\n".join(text_blocks) if text_blocks else json.dumps(data, ensure_ascii=False)
        raise RuntimeError(f"Google returned no video: {details}")
    return assets


class GoogleBackend(NativeBackend):
    op: str = ""
    retryable = False

    async def _run(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        op = self.op
        p = _params(op, {k: v for k, v in inputs.items() if not isinstance(v, (bytes, bytearray))})
        prompt = str(p.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("Prompt is empty")
        price = estimate(op, p)
        account = status()
        if account.get("balance") is not None and account["balance"] < price:
            raise RuntimeError(f"Estimated price ${price:.3f} is above the remaining Google balance ${account['balance']:.2f}. "
                               "Correct the balance in Settings if Google shows more.")
        model = p["model"]
        key = await api_key()
        async with httpx.AsyncClient(timeout=900) as client:
            if op == "video":
                uploaded_videos: list[tuple[str, str]] = []
                for slot in VIDEO_VIDEO_SLOTS:
                    value = inputs.get(slot)
                    if not (isinstance(value, (bytes, bytearray)) and len(value) > 0):
                        continue
                    raw = bytes(value)
                    mime = _video_mime(raw)
                    file_meta = await _upload_file_and_wait(client, key, raw, mime, slot)
                    uri = file_meta.get("uri") or (f"{API_BASE}/v1beta/{file_meta['name']}" if file_meta.get("name") else "")
                    if not uri:
                        raise RuntimeError(f"Google Files API did not return a uri for {slot}: {json.dumps(file_meta, ensure_ascii=False)}")
                    returned_mime = file_meta.get("mimeType") or file_meta.get("mime_type") or mime
                    uploaded_videos.append((uri, returned_mime))
                request = build_video_request(p, inputs, uploaded_videos)
                resp = await client.post(INTERACTIONS_ENDPOINT, headers={"x-goog-api-key": key}, json=request)
                _raise_for_google_error(resp)
                data = resp.json()
                assets = await read_video_response(client, key, data, model)
                usd = price
            else:
                request = build_request(op, p, inputs)
                resp = await client.post(ENDPOINT.format(model=model), headers={"x-goog-api-key": key},
                                         json=request)
                _raise_for_google_error(resp)
                data = resp.json()
                assets = await read_response(client, key, data, model, op)
                usd = _actual(op, model, data.get("usageMetadata"), price)
        await record_spend(op, model, usd)
        tag_cost(assets, usd)
        return assets


BACKENDS = {op: type(f"Google{op.title()}Backend", (GoogleBackend,), {"op": op}) for op in OPS}
