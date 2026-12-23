"""Parsing and state logic of core/comfy_log.py (no network, no database).

    cd backend && .venv/bin/python ../scripts/comfy_log_unit_test.py
"""
import asyncio
import sys
import tempfile
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.core import comfy_log as cl  # noqa: E402

BAR = "\r 64%|######4   | 16/25 [01:20<00:51,  5.69s/it]"
assert cl.parse_progress(BAR) == {"percent": 64, "step": 16, "max": 25, "elapsed": "01:20", "remaining": "00:51", "rate": "5.69s/it"}
first = cl.parse_progress("\r  0%|          | 0/25 [00:00<?, ?it/s,   Model Initializing ...  ]")
assert first["remaining"] is None and first["rate"] is None and first["max"] == 25, first
assert cl.split_entry({"t": "1", "m": "\x1b[32m[INFO]\x1b[0m got prompt\n"})[0]["text"] == "[INFO] got prompt"
assert cl.split_entry({"t": "1", "m": "Traceback (most recent call last):\n  File x\n"})[0]["level"] == "error"

a, b, c = ({"t": f"2026-01-01T00:00:0{i}", "m": f"line {i}\n"} for i in range(3))
assert cl.new_entries([a, b, c], None) == [a, b, c]
assert cl.new_entries([a, b, c], (b["t"], b["m"])) == [c]
assert cl.new_entries([b, c], (a["t"], a["m"])) == [b, c], "ring buffer wrapped"
assert cl.new_entries([a, b], (b["t"], b["m"])) == []

with tempfile.TemporaryDirectory() as tmp:
    log = cl.ComfyLog("x", Path(tmp) / "x.jsonl")
    log.add([a, {"t": "2026-01-01T00:00:05", "m": BAR}, {"t": "2026-01-01T00:00:06", "m": BAR.replace("16/25", "17/25")}])
    assert len(log.lines) == 2 and log.lines[-1]["progress"]["step"] == 17, "a bar is one line"
    again = cl.ComfyLog("x", Path(tmp) / "x.jsonl")
    again.load()
    assert list(again.lines) == list(log.lines) and again.last == log.last, "survives a restart"

    assert log.status()["state"] == "unknown"
    log.checked_at, log.alive = time.time(), True
    assert log.status()["state"] == "idle"
    log.queue = 1
    assert log.status()["state"] == "working"
    log.moved_at = time.time() - cl.SILENT_AFTER_S - 1
    assert log.status()["state"] == "silent"

    # Blocked while loading a model != switched off.
    cl._logs["x"] = log
    real = httpx.AsyncClient.get

    def failing(error):
        async def get(self, url, **kw):
            raise error("x")
        return get

    try:
        httpx.AsyncClient.get = failing(httpx.ReadTimeout)
        asyncio.run(cl.poll_backend("x", "h:1"))
        assert log.status()["state"] == "silent" and log.status()["blocked"]
        fresh = cl._logs["y"] = cl.ComfyLog("y", Path(tmp) / "y.jsonl")
        asyncio.run(cl.poll_backend("y", "h:1"))
        assert fresh.status()["state"] == "working", "blocked on the very first look is not down or idle"
        httpx.AsyncClient.get = failing(httpx.ConnectError)
        asyncio.run(cl.poll_backend("x", "h:1"))
        assert log.status()["state"] == "down"
    finally:
        httpx.AsyncClient.get = real
print("OK")
