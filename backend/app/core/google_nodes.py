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
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
BILLING_URL = "https://aistudio.google.com/billing"
LEDGER = BASE_DIR / ".google-account.json"
_lock = asyncio.Lock()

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
                *[{"name": f"image_{i}", "type": "image", "label": f"Reference {i}", "required": False} for i in range(1, 3)],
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
            parts.append({"inline_data": {"mime_type": _mime(value), "data": base64.b64encode(value).decode()}})
    config: dict[str, Any] = {}
    if op == "image":
        img = {"imageSize": p["image_size"]}
        if p["aspect_ratio"] != "Auto":
            img["aspectRatio"] = p["aspect_ratio"]
        config = {"responseModalities": ["IMAGE"], "imageConfig": img}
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


class GoogleBackend(NativeBackend):
    op: str = ""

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
        request = build_request(op, p, inputs)
        key = await api_key()
        async with httpx.AsyncClient(timeout=900) as client:
            resp = await client.post(ENDPOINT.format(model=model), headers={"x-goog-api-key": key},
                                     json=request)
            if resp.status_code >= 400:
                try:
                    msg = resp.json().get("error", {}).get("message", "")
                except ValueError:
                    msg = ""
                raise RuntimeError(f"Google API {resp.status_code}: {msg[:400]}")
            data = resp.json()
            assets = await read_response(client, key, data, model, op)
        usd = _actual(op, model, data.get("usageMetadata"), price)
        await record_spend(op, model, usd)
        tag_cost(assets, usd)
        return assets


BACKENDS = {op: type(f"Google{op.title()}Backend", (GoogleBackend,), {"op": op}) for op in OPS}
