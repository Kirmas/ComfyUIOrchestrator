"""Native nodes must not stop the event loop, and a stuck loop must be named in
the log. Run: backend/.venv/bin/python scripts/native_nodes_off_loop_test.py"""
import asyncio
import io
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import numpy as np
import uvloop
from PIL import Image, ImageFilter

from app.core.native_backend import _dilate_square
from app.core.loop_watch import loop_watch
from app.core.node_types import NATIVE_NODE_TYPES


def png(size: int, mode: str = "RGB") -> bytes:
    rng = np.random.default_rng(1)
    if mode == "L":
        arr = np.zeros((size, size), np.uint8)
        arr[size // 4:size // 2, size // 4:size // 2] = 255
    else:
        arr = rng.integers(0, 255, (size, size, 3), np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, "PNG", compress_level=1)
    return buf.getvalue()


async def longest_gap(work) -> tuple[float, float, object]:
    task = asyncio.ensure_future(work)
    start = last = time.monotonic()
    gap = 0.0
    while not task.done():
        await asyncio.sleep(0.005)
        now = time.monotonic()
        gap, last = max(gap, now - last), now
    return gap, last - start, task.result()


def check_dilate() -> None:
    """The replacement for Pillow's filters gives the same pixels."""
    rng = np.random.default_rng(2)
    for h, w, r in [(40, 60, 1), (61, 33, 4), (50, 50, 24), (30, 90, 10)]:
        for density in (0.003, 0.5, 0.99):
            fg = rng.random((h, w)) < density
            img = Image.fromarray(fg.astype(np.uint8) * 255)
            grown = np.asarray(img.filter(ImageFilter.MaxFilter(2 * r + 1))) > 127
            shrunk = np.asarray(img.filter(ImageFilter.MinFilter(2 * r + 1))) > 127
            assert (_dilate_square(fg, r) == grown).all() and (~_dilate_square(~fg, r) == shrunk).all(), (h, w, r)


async def main() -> None:
    check_dilate()
    picture, mask = png(3000), png(2000, "L")
    heads = {f"{part}_{i}": picture for part in ("head", "body") for i in range(1, 5)}
    cases = {
        "resize": {"image": picture, "size": 2500},
        "crop": {"image": picture},
        "transplant": {"target": picture, "source": picture},
        "mask": {"image": picture},
        "merge_mask": {"mask_a": mask, "mask_b": mask},
        "scale_mask": {"mask": mask, "scale_percent": 20},
        "character_chart": {**heads, "width": 4000, "height": 2400},
        "gemini_watermark_remove": {"image": picture},
    }
    for slug, inputs in cases.items():
        node = NATIVE_NODE_TYPES.get(slug)
        if node is None:
            print(f"  skip {slug} (not in this copy)")
            continue
        backend = node.backend_cls()
        gap, total, job = await longest_gap(backend.submit({}, inputs))
        error = await backend.error_detail(job)
        assert error is None, f"{slug}: {error}"
        assert (await backend.result(job))[0].data.startswith(b"\x89PNG"), slug
        print(f"  {slug}: {total:.2f} s of work, loop stopped for at most {gap * 1000:.0f} ms")
        assert gap < 0.3, f"{slug} blocked the loop for {gap:.2f} s"

    # An error in the thread still reaches the node.
    backend = NATIVE_NODE_TYPES["resize"].backend_cls()
    assert "greater than 0" in await backend.error_detail(await backend.submit({}, {"image": picture, "size": -1}))

    records: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda r: records.append(r.getMessage())
    logging.getLogger("app.core.loop_watch").addHandler(handler)
    watch = asyncio.create_task(loop_watch())
    await asyncio.sleep(0.3)
    time.sleep(1.8)  # the freeze to be named
    await asyncio.sleep(0.6)
    watch.cancel()
    assert any("time.sleep(1.8)" in r for r in records), records
    assert any("was blocked for" in r for r in records), records
    print("OK")


uvloop.run(main())
