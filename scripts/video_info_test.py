"""Tests for core/video_info.py and MCP video inspection (get_candidates / view_asset).

Run: backend/.venv/bin/python scripts/video_info_test.py
"""
from __future__ import annotations

import asyncio
import io
import os
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import av
import numpy as np
from PIL import Image, ImageDraw

from app.core import video_info


def make_video(width: int, height: int, fps: int, num_frames: int, *, draw_numbers: bool = True) -> bytes:
    buf = io.BytesIO()
    with av.open(buf, "w", format="mp4") as out:
        stream = out.add_stream("libx264", rate=fps)
        stream.width = width
        stream.height = height
        stream.pix_fmt = "yuv420p"
        stream.options = {"g": str(max(1, fps)), "preset": "ultrafast"}
        for i in range(num_frames):
            # Distinct background gradient per frame so frames are visually distinguishable.
            r = int((i / max(1, num_frames - 1)) * 220) + 20
            g = int(((i * 37) % 200)) + 20
            b = 240 - r
            arr = np.full((height, width, 3), (r, g, b), dtype=np.uint8)
            if draw_numbers:
                # Put a bright white square in the center so region-crop test can verify it.
                img = Image.fromarray(arr, mode="RGB")
                d = ImageDraw.Draw(img)
                cw, ch = width // 4, height // 4
                d.rectangle((cw, ch, width - cw, height - ch), fill=(250, 250, 250))
                d.text((cw + 8, ch + 8), f"F{i}", fill=(10, 10, 10))
                arr = np.asarray(img)
            frame = av.VideoFrame.from_ndarray(arr, format="rgb24")
            for pkt in stream.encode(frame):
                out.mux(pkt)
        for pkt in stream.encode():
            out.mux(pkt)
    return buf.getvalue()


def test_unit() -> None:
    # 1. Landscape 16:9, 72 frames @ 24fps = 3.0s
    land = make_video(640, 360, 24, 72)
    res = video_info.inspect_video(land)
    assert res["mode"] == "sheet", res["mode"]
    assert res["grid"] == (3, 4), f"expected (3, 4) for 16:9 12-frame sheet, got {res['grid']}"
    assert res["size"][0] <= video_info.DEFAULT_MAX_PX and res["size"][1] <= video_info.DEFAULT_MAX_PX
    ts = res["timestamps"]
    assert len(ts) == 12, len(ts)
    assert ts[0][1] == 0, f"first frame index expected 0, got {ts[0]}"
    assert ts[-1][1] == 71, f"last frame index expected 71, got {ts[-1]}"
    meta = res["meta"]
    assert meta["width"] == 640 and meta["height"] == 360
    assert abs(meta["fps"] - 24.0) < 0.1, meta
    assert abs(meta["duration_sec"] - 3.0) < 0.1, meta
    assert meta["has_audio"] is False
    with Image.open(io.BytesIO(res["data"])) as img:
        assert img.format == "JPEG"
        assert img.size == res["size"]

    # 2. Portrait 9:16, 48 frames @ 24fps = 2.0s
    port = make_video(360, 640, 24, 48)
    res_p = video_info.inspect_video(port)
    assert res_p["mode"] == "sheet"
    assert res_p["grid"] == (4, 3), f"expected (4, 3) for 9:16 12-frame sheet, got {res_p['grid']}"
    assert res_p["timestamps"][0][1] == 0
    assert res_p["timestamps"][-1][1] == 47

    # 3. Tiny 4-frame video -> 4 unique timestamps (no duplicates)
    tiny = make_video(320, 180, 24, 4)
    res_t = video_info.inspect_video(tiny)
    assert res_t["mode"] == "sheet"
    indices = [idx for _, idx in res_t["timestamps"]]
    assert indices == [0, 1, 2, 3], f"expected [0,1,2,3], got {indices}"

    # 4. Time window start_sec=1.0, end_sec=2.0, frames=4
    res_win = video_info.inspect_video(land, start_sec=1.0, end_sec=2.0, frames=4)
    assert res_win["mode"] == "sheet"
    win_times = [t for t, _ in res_win["timestamps"]]
    assert len(win_times) == 4, win_times
    assert all(0.95 <= t <= 2.05 for t in win_times), win_times

    # 5. Single frame at start_sec=1.5
    res_one = video_info.inspect_video(land, start_sec=1.5, frames=1)
    assert res_one["mode"] == "frames"
    assert len(res_one["frames"]) == 1
    assert abs(res_one["frames"][0]["time_sec"] - 1.5) < 0.06, res_one["frames"][0]
    with Image.open(io.BytesIO(res_one["frames"][0]["data"])) as img:
        assert img.format == "JPEG"
        assert img.size == (640, 360)

    # 6. Separate frames (2 -> first and last); >8 raises ValueError
    res_sep = video_info.inspect_video(land, frames=2, separate=True)
    assert res_sep["mode"] == "frames"
    assert len(res_sep["frames"]) == 2
    assert res_sep["frames"][0]["index"] == 0
    assert res_sep["frames"][1]["index"] == 71
    try:
        video_info.inspect_video(land, frames=9, separate=True)
        raise AssertionError("expected ValueError for separate=True with frames=9")
    except ValueError:
        pass

    # 7. Region crop [0.25, 0.25, 0.75, 0.75] hits the white center box
    res_reg = video_info.inspect_video(land, start_sec=0.0, frames=1, region=[0.25, 0.25, 0.75, 0.75])
    with Image.open(io.BytesIO(res_reg["frames"][0]["data"])) as img:
        assert img.size == (320, 180), img.size
        mean_rgb = np.asarray(img).mean(axis=(0, 1))
        assert mean_rgb.min() > 210, f"expected mostly white center crop, got mean RGB {mean_rgb}"

    # 8. Seek path: 960-frame small 64x64 video (> _SEQUENTIAL_FRAME_LIMIT=900)
    long_vid = make_video(64, 64, 24, 960, draw_numbers=False)
    res_long = video_info.inspect_video(long_vid)
    assert res_long["mode"] == "sheet"
    lt = [t for t, _ in res_long["timestamps"]]
    assert len(lt) == 12, len(lt)
    assert lt[0] < 1.0, lt
    assert lt[-1] > 38.0, lt
    assert all(lt[i] < lt[i + 1] for i in range(len(lt) - 1)), f"timestamps not strictly increasing: {lt}"

    # 9. Formatting summary sanity
    s = video_info.format_video_summary("abc-123", res)
    assert "640x360" in s and "3.00s" in s and "12-frame contact sheet" in s and "view_asset" in s, s
    s_no_hint = video_info.format_video_summary("abc-123", res_one, include_hint=False)
    assert "view_asset" not in s_no_hint and "frame at" in s_no_hint, s_no_hint

    # 10. Invalid region/times
    for bad_region in ([0.5, 0.5], [0.6, 0.1, 0.4, 0.9], [-0.1, 0.0, 0.5, 0.5]):
        try:
            video_info.validate_region(bad_region)
            raise AssertionError(f"expected ValueError for {bad_region}")
        except ValueError:
            pass
    try:
        video_info.inspect_video(land, start_sec=2.0, end_sec=1.0)
        raise AssertionError("expected ValueError for end_sec < start_sec")
    except ValueError:
        pass
    print("[PASS] unit tests")


async def test_threads_and_mcp() -> None:
    land = await asyncio.to_thread(make_video, 640, 360, 24, 72)

    # Thread-leak check: PyAV threads=1 must not leave a Reformatter pool behind.
    before = len(os.listdir("/proc/self/task"))
    await asyncio.to_thread(video_info.inspect_video, land)
    long_vid = await asyncio.to_thread(make_video, 64, 64, 24, 960, draw_numbers=False)
    await asyncio.to_thread(video_info.inspect_video, long_vid)
    after = len(os.listdir("/proc/self/task"))
    assert after <= before + 2, f"inspect_video left threads behind: {before} -> {after}"
    print(f"[PASS] thread check ({before} -> {after})")

    # End-to-end MCP tool test with scratch SQLite DB + temp media dir.
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        media_dir = tmp_path / "media"
        media_dir.mkdir()
        db_url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"

        os.environ["DATABASE_URL"] = db_url
        os.environ["MEDIA_DIR"] = str(media_dir)
        os.environ["CACHE_DIR"] = str(tmp_path / "cache")

        from app.config import get_settings
        from app.core.storage import get_storage
        import importlib
        import app.db.base as db_base

        get_settings.cache_clear()
        get_storage.cache_clear()

        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        engine = create_async_engine(db_url)
        async with engine.begin() as conn:
            await conn.run_sync(db_base.Base.metadata.create_all)

        new_maker = async_sessionmaker(engine, expire_on_commit=False)
        db_base.engine = engine
        db_base.async_session_maker = new_maker

        # Reload modules that bound async_session_maker at import time.
        import app.mcp.tools as mcp_tools
        import app.mcp.client as mcp_client

        mcp_tools.async_session_maker = new_maker

        # Use the real FastAPI app via ASGITransport for get_candidates' /api/nodes/{id}/outputs call.
        from app.db.models import Asset, AssetKind, Node, NodeKind, Project, Track
        from httpx import ASGITransport, AsyncClient
        from contextlib import asynccontextmanager

        storage = get_storage()
        vid_key = await storage.put_object(land, "video/mp4", kind=AssetKind.video)
        png_buf = io.BytesIO()
        Image.new("RGB", (64, 64), (10, 120, 220)).save(png_buf, "PNG")
        img_key = await storage.put_object(png_buf.getvalue(), "image/png", kind=AssetKind.image)

        async with new_maker() as db:
            project = Project(name="vid-test")
            db.add(project)
            await db.flush()
            track = Track(project_id=project.id)
            db.add(track)
            await db.flush()
            node = Node(track_id=track.id, step_index=0, kind=NodeKind.asset, node_type="asset.single")
            db.add(node)
            await db.flush()
            vid_asset = Asset(
                node_id=node.id,
                project_id=project.id,
                storage_key=vid_key,
                mime_type="video/mp4",
                kind=AssetKind.video,
                selected=True,
                meta={},
            )
            img_asset = Asset(
                node_id=node.id,
                project_id=project.id,
                storage_key=img_key,
                mime_type="image/png",
                kind=AssetKind.image,
                selected=False,
                meta={},
            )
            db.add_all([vid_asset, img_asset])
            await db.commit()
            node_id = str(node.id)
            vid_id = str(vid_asset.id)
            img_id = str(img_asset.id)

        from app.api.routes.assets import to_asset_read
        from fastapi import FastAPI

        mini_app = FastAPI()

        @mini_app.get(f"/api/nodes/{node_id}/outputs")
        async def _outputs():
            async with new_maker() as db:
                return [
                    to_asset_read(await db.get(Asset, uuid.UUID(vid_id))).model_dump(mode="json"),
                    to_asset_read(await db.get(Asset, uuid.UUID(img_id))).model_dump(mode="json"),
                ]

        @asynccontextmanager
        async def _fake_client():
            async with AsyncClient(transport=ASGITransport(app=mini_app), base_url="http://test") as c:
                yield c

        mcp_tools.get_client = _fake_client

        # get_candidates returns video contact sheet + image
        cands = await mcp_tools.get_candidates(node_id)
        img_blocks = [b for b in cands if hasattr(b, "data") and hasattr(b, "_format")]
        text_blocks = [
            b["text"] if isinstance(b, dict) else b
            for b in cands
            if isinstance(b, (dict, str))
        ]
        assert len(img_blocks) == 2, f"expected 2 image blocks (video sheet + png), got {len(img_blocks)}"
        assert "'kind': 'video'" in text_blocks[0] and "'duration_ms':" in text_blocks[0], text_blocks[0]
        assert any("contact sheet" in t for t in text_blocks), text_blocks

        # view_asset default sheet
        va = await mcp_tools.view_asset(vid_id)
        assert len(va) == 2 and "12-frame contact sheet" in va[0], va[0]

        # view_asset time slice
        va_win = await mcp_tools.view_asset(vid_id, start_sec=1.0, end_sec=2.0, frames=4)
        assert len(va_win) == 2 and "4-frame contact sheet" in va_win[0], va_win[0]

        # view_asset single frame
        va_one = await mcp_tools.view_asset(vid_id, start_sec=1.5, frames=1)
        assert len(va_one) == 2 and "frame at" in va_one[0], va_one[0]

        # view_asset separate frames
        va_sep = await mcp_tools.view_asset(vid_id, frames=3, separate=True)
        assert len(va_sep) == 1 + 3 * 2, f"expected summary + 3*(label,image), got {len(va_sep)}"

        # view_asset invalid video param on image raises ValueError
        try:
            await mcp_tools.view_asset(img_id, start_sec=0.5)
            raise AssertionError("expected ValueError when passing start_sec to an image asset")
        except ValueError as exc:
            assert "only apply to video assets" in str(exc), exc

        await engine.dispose()
        print("[PASS] MCP get_candidates / view_asset tests")


def main() -> None:
    test_unit()
    asyncio.run(test_threads_and_mcp())
    print("ALL OK")


if __name__ == "__main__":
    main()
