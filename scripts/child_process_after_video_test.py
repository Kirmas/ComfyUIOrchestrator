"""A child process must start after a video preview was made (the 2026-12-24
site-wide hang). Run: backend/.venv/bin/python scripts/child_process_after_video_test.py"""
import asyncio
import faulthandler
import io
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import av
import numpy as np
import uvloop

from app.core.asset_preview import VideoPreviewProducer
from app.core.child_process import ChildProcess
from app.core.native_backend import extract_video_frame


def threads() -> int:
    return len(os.listdir("/proc/self/task"))


def make_video() -> bytes:
    buf = io.BytesIO()
    with av.open(buf, "w", format="mp4") as out:
        stream = out.add_stream("libx264", rate=24)
        stream.width = stream.height = 256
        stream.pix_fmt = "yuv420p"
        for i in range(24):
            frame = av.VideoFrame.from_ndarray(np.full((256, 256, 3), i * 9, np.uint8), format="rgb24")
            out.mux(stream.encode(frame))
        out.mux(stream.encode())
    return buf.getvalue()


def leave_pool(video: bytes) -> None:
    """What the old preview did: a multi-threaded conversion, its pool kept by PyAV."""
    with av.open(io.BytesIO(video)) as container:
        next(container.decode(video=0)).to_image()


async def main() -> None:
    video = await asyncio.to_thread(make_video)
    before = threads()
    preview = await asyncio.to_thread(VideoPreviewProducer().build, video, 60000)
    assert preview and preview[1]["width"] == 256 and preview[1]["duration_ms"] == 1000, preview
    assert (await asyncio.to_thread(extract_video_frame, video, 3)).startswith(b"\x89PNG")
    # One more worker thread of asyncio's own may appear.
    assert threads() <= before + 2, f"video work left threads behind: {before} -> {threads()}"

    await asyncio.to_thread(leave_pool, video)
    assert threads() > before + 2 or os.cpu_count() < 4, "the pool this test needs was not created"
    for _ in range(20):
        proc = await ChildProcess.start(["/bin/sh", "-c", "exit 3"], start_new_session=True, stdout=subprocess.DEVNULL)
        assert await asyncio.wait_for(proc.wait(), 5) == 3
    proc = await ChildProcess.start(["/bin/sleep", "60"], start_new_session=True)
    assert proc.returncode is None and os.getsid(proc.pid) == proc.pid
    try:
        await asyncio.wait_for(proc.wait(), 0.2)
        raise AssertionError("wait() returned while the child was running")
    except asyncio.TimeoutError:
        pass
    proc.kill()
    assert await asyncio.wait_for(proc.wait(), 5) == -9
    print("OK")


faulthandler.dump_traceback_later(40, exit=True)  # a regression is a hang, so never wait for it
uvloop.run(main())
