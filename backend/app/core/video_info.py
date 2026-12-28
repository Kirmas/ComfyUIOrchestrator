"""What is in a video asset, for an agent that can't open a player.

`inspect_video(data, ...)` returns video metadata plus either a timestamped
contact sheet (one JPEG grid) or separate JPEG frames for closer inspection.
`format_video_summary(...)` renders the concise text description that sits
beside the image block(s) in MCP tool responses.

CRITICAL (see core/child_process.py): every PyAV `frame.to_image(...)` call
MUST pass `threads=1`. PyAV's multi-threaded VideoReformatter keeps a thread
pool in thread-local storage that deadlocks uvloop's fork() on subprocess
start (the 2026-12-24 site-wide hang).
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass
from typing import Any

import av
from PIL import Image, ImageDraw, ImageFont

DEFAULT_SHEET_FRAMES = 12
MAX_SHEET_FRAMES = 24
DEFAULT_SEPARATE_FRAMES = 6
MAX_SEPARATE_FRAMES = 8
DEFAULT_MAX_PX = 1568
JPEG_QUALITY = 88
_SINGLE_FRAME_JPEG_QUALITY = 90
_TILE_GAP = 4
_BG_COLOR = (20, 20, 24)
_FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
_SEQUENTIAL_FRAME_LIMIT = 900


@dataclass
class _PickedFrame:
    image: Image.Image
    time_sec: float
    index: int | None


def validate_region(region: list[float] | None) -> None:
    if region is None:
        return
    if len(region) != 4 or not (0 <= region[0] < region[2] <= 1 and 0 <= region[1] < region[3] <= 1):
        raise ValueError(
            "region must be [left, top, right, bottom], fractions of the image with left < right and top < bottom"
        )


def crop_region(img: Image.Image, region: list[float]) -> Image.Image:
    """Crop fractional [left, top, right, bottom] with outward whole-pixel
    rounding so a thin strip never rounds away to 0 px."""
    width, height = img.size
    left_f, top_f, right_f, bottom_f = region
    left = math.floor(left_f * width)
    top = math.floor(top_f * height)
    right = max(left + 1, math.ceil(right_f * width))
    bottom = max(top + 1, math.ceil(bottom_f * height))
    return img.crop((left, top, right, bottom))


def _choose_grid(n: int, aspect: float, max_px: int, native_w: int) -> tuple[int, int, int, int]:
    """Pick (cols, rows, tile_w, tile_h) maximizing legible tile width within
    max_px x max_px for the given frame aspect ratio."""
    aspect = aspect if aspect > 0 else 1.0
    best_key: tuple[int, int] | None = None
    best: tuple[int, int, int, int] = (1, n, max(1, native_w), max(1, int(round(native_w / aspect))))
    for cols in range(1, n + 1):
        rows = math.ceil(n / cols)
        avail_w = max_px - _TILE_GAP * (cols + 1)
        avail_h = max_px - _TILE_GAP * (rows + 1)
        if avail_w <= 0 or avail_h <= 0:
            continue
        tile_w = min(avail_w / cols, (avail_h / rows) * aspect, float(native_w))
        if tile_w < 1:
            continue
        tile_w_int = max(1, int(tile_w))
        tile_h_int = max(1, int(round(tile_w_int / aspect)))
        # Guard against rounding pushing height slightly over avail_h/rows.
        max_tile_h = max(1, int(avail_h / rows))
        if tile_h_int > max_tile_h:
            tile_h_int = max_tile_h
            tile_w_int = max(1, int(tile_h_int * aspect))
        key = (tile_w_int, -(cols * rows - n))
        if best_key is None or key > best_key:
            best_key = key
            best = (cols, rows, tile_w_int, tile_h_int)
    return best


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.truetype(_FONT_PATH, size=size)
    except OSError:
        return ImageFont.load_default()


def _format_ts(time_sec: float, duration_sec: float, index: int | None) -> str:
    label = f"{time_sec:.2f}s" if duration_sec < 10 else f"{time_sec:.1f}s"
    if index is not None:
        label = f"{label} #{index}"
    return label


def _frame_time(frame: av.VideoFrame, time_base: float, fps: float, fallback_idx: int) -> float:
    if frame.pts is not None and time_base > 0:
        return max(0.0, float(frame.pts) * time_base)
    if fps > 0:
        return max(0.0, fallback_idx / fps)
    return 0.0


def _decode_sequential(
    container: av.container.InputContainer,
    stream: av.video.stream.VideoStream,
    targets: list[float],
    win_start: float,
    win_end: float,
    end_sec: float | None,
    time_base: float,
    fps: float,
) -> tuple[list[_PickedFrame], int | None, float]:
    picked: list[_PickedFrame] = []
    target_pos = 0
    last_picked_idx: int | None = None
    last_in_window: tuple[av.VideoFrame, float, int] | None = None
    decoded_count = 0
    last_t = 0.0
    broke_early = False

    for idx, frame in enumerate(container.decode(stream)):
        decoded_count = idx + 1
        t_sec = _frame_time(frame, time_base, fps, idx)
        last_t = max(last_t, t_sec)

        if t_sec < win_start - 1e-4:
            continue

        in_window = end_sec is None or t_sec <= win_end + 1e-4
        if in_window:
            last_in_window = (frame, t_sec, idx)

        while target_pos < len(targets) and t_sec >= targets[target_pos] - 1e-4:
            if last_picked_idx != idx:
                picked.append(_PickedFrame(frame.to_image(threads=1).convert("RGB"), t_sec, idx))
                last_picked_idx = idx
            while target_pos < len(targets) and t_sec >= targets[target_pos] - 1e-4:
                target_pos += 1

        if end_sec is not None and t_sec > win_end + 1e-4 and target_pos >= len(targets):
            broke_early = True
            break

    # If the final target slightly overshot the last frame's PTS, append the
    # real final in-window frame (unless it was already picked).
    if target_pos < len(targets) and last_in_window is not None and last_in_window[2] != last_picked_idx:
        raw_frame, t_sec, idx = last_in_window
        picked.append(_PickedFrame(raw_frame.to_image(threads=1).convert("RGB"), t_sec, idx))

    exact_total = None if broke_early else (decoded_count or None)
    return picked, exact_total, last_t


def _decode_with_seek(
    container: av.container.InputContainer,
    stream: av.video.stream.VideoStream,
    targets: list[float],
    time_base: float,
    fps: float,
) -> list[_PickedFrame]:
    picked: list[_PickedFrame] = []
    seen_keys: set[tuple[str, int]] = set()
    for t_target in targets:
        if time_base > 0:
            seek_pts = int(max(0.0, t_target) / time_base)
            try:
                container.seek(seek_pts, stream=stream, backward=True, any_frame=False)
            except (av.error.FFmpegError, ValueError):
                try:
                    container.seek(0)
                except (av.error.FFmpegError, ValueError):
                    pass
        else:
            try:
                container.seek(0)
            except (av.error.FFmpegError, ValueError):
                pass

        chosen: tuple[av.VideoFrame, float] | None = None
        last_seen: tuple[av.VideoFrame, float] | None = None
        for idx, frame in enumerate(container.decode(stream)):
            t_sec = _frame_time(frame, time_base, fps, idx)
            last_seen = (frame, t_sec)
            if t_sec >= t_target - 1e-4:
                chosen = (frame, t_sec)
                break
        if chosen is None:
            chosen = last_seen
        if chosen is None:
            continue
        raw_frame, t_sec = chosen
        dedup_key = ("pts", int(raw_frame.pts)) if raw_frame.pts is not None else ("t", int(round(t_sec * 10000)))
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        picked.append(_PickedFrame(raw_frame.to_image(threads=1).convert("RGB"), t_sec, None))
    return picked


def _save_jpeg(img: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def inspect_video(
    data: bytes,
    *,
    max_px: int = DEFAULT_MAX_PX,
    region: list[float] | None = None,
    start_sec: float | None = None,
    end_sec: float | None = None,
    frames: int | None = None,
    separate: bool = False,
) -> dict[str, Any]:
    """Decode sampled frames from a video and return either a labelled contact
    sheet JPEG or separate frame JPEGs alongside stream metadata."""
    validate_region(region)
    if start_sec is not None and start_sec < 0:
        raise ValueError("start_sec must be >= 0")
    if end_sec is not None and end_sec < 0:
        raise ValueError("end_sec must be >= 0")
    if start_sec is not None and end_sec is not None and end_sec < start_sec:
        raise ValueError("end_sec must be >= start_sec")

    if separate:
        count = DEFAULT_SEPARATE_FRAMES if frames is None else int(frames)
        if not (1 <= count <= MAX_SEPARATE_FRAMES):
            raise ValueError(f"frames must be between 1 and {MAX_SEPARATE_FRAMES} when separate=True")
    else:
        count = DEFAULT_SHEET_FRAMES if frames is None else int(frames)
        if not (1 <= count <= MAX_SHEET_FRAMES):
            raise ValueError(f"frames must be between 1 and {MAX_SHEET_FRAMES}")

    with av.open(io.BytesIO(data)) as container:
        if not container.streams.video:
            raise ValueError("no video stream found")
        stream = container.streams.video[0]
        width = stream.width or stream.codec_context.width or 0
        height = stream.height or stream.codec_context.height or 0
        rate = stream.average_rate or stream.base_rate
        fps = float(rate) if rate and float(rate) > 0 else 0.0
        time_base = float(stream.time_base) if stream.time_base else 0.0
        frame_count: int | None = int(stream.frames) if stream.frames and stream.frames > 0 else None
        video_codec = stream.codec_context.name if stream.codec_context else None

        duration_sec = 0.0
        if stream.duration and time_base > 0:
            duration_sec = float(stream.duration) * time_base
        elif container.duration is not None and av.time_base:
            duration_sec = float(container.duration) / float(av.time_base)

        has_audio = bool(container.streams.audio)
        audio_codec = None
        audio_sample_rate = None
        audio_channels = None
        if has_audio:
            astream = container.streams.audio[0]
            audio_codec = astream.codec_context.name if astream.codec_context else None
            audio_sample_rate = astream.rate or None
            audio_channels = getattr(astream, "channels", None) or None

        if duration_sec <= 0:
            pkt_count = 0
            max_pts_sec = 0.0
            for pkt in container.demux(stream):
                if pkt.dts is None and pkt.pts is None:
                    continue
                pkt_count += 1
                if pkt.pts is not None and time_base > 0:
                    max_pts_sec = max(max_pts_sec, float(pkt.pts) * time_base)
            if pkt_count > 0 and frame_count is None:
                frame_count = pkt_count
            if max_pts_sec > 0:
                duration_sec = max_pts_sec + (1.0 / fps if fps > 0 else 0.0)
            elif pkt_count > 0 and fps > 0:
                duration_sec = pkt_count / fps
            try:
                container.seek(0)
            except (av.error.FFmpegError, ValueError):
                pass

        if duration_sec > 0:
            win_start = min(start_sec if start_sec is not None else 0.0, duration_sec)
            win_end = min(end_sec if end_sec is not None else duration_sec, duration_sec)
            if win_end < win_start:
                win_start = win_end
        else:
            win_start = start_sec if start_sec is not None else 0.0
            win_end = end_sec if end_sec is not None else win_start

        frame_step = (1.0 / fps) if fps > 0 else 0.0
        if count == 1:
            if start_sec is not None and end_sec is None:
                targets = [win_start]
            elif end_sec is not None:
                targets = [0.5 * (win_start + win_end)]
            else:
                targets = [0.0]
        else:
            if end_sec is None or (duration_sec > 0 and end_sec >= duration_sec - 0.5 * frame_step):
                eff_end = max(win_start, win_end - frame_step)
            else:
                eff_end = win_end
            if eff_end <= win_start:
                targets = [win_start]
            else:
                targets = [win_start + (eff_end - win_start) * i / (count - 1) for i in range(count)]

        est_frames = frame_count if frame_count is not None else int(math.ceil(duration_sec * (fps or 24.0)))
        win_est_frames = int(math.ceil(max(0.0, win_end - win_start) * (fps or 24.0))) if duration_sec > 0 else 0
        use_sequential = (
            duration_sec <= 0
            or est_frames <= _SEQUENTIAL_FRAME_LIMIT
            or (end_sec is not None and win_est_frames <= _SEQUENTIAL_FRAME_LIMIT)
        )

        # If a long video only asks for a short slice far into the file, seek
        # directly instead of decoding from frame 0.
        if use_sequential and win_start > 0 and int(win_start * (fps or 24.0)) > _SEQUENTIAL_FRAME_LIMIT:
            use_sequential = False

        if use_sequential:
            picked, exact_total, last_t = _decode_sequential(
                container, stream, targets, win_start, win_end, end_sec, time_base, fps
            )
            if exact_total is not None and frame_count is None:
                frame_count = exact_total
            if duration_sec <= 0 and last_t > 0:
                duration_sec = last_t + (1.0 / fps if fps > 0 else 0.0)
        else:
            picked = _decode_with_seek(container, stream, targets, time_base, fps)

    if not picked:
        raise ValueError("no frames could be decoded from video")

    if (not width or not height) and picked:
        width, height = picked[0].image.size

    if region is not None:
        picked = [_PickedFrame(crop_region(f.image, region), f.time_sec, f.index) for f in picked]

    meta: dict[str, Any] = {
        "width": width,
        "height": height,
        "fps": round(fps, 3) if fps > 0 else None,
        "duration_sec": round(duration_sec, 3) if duration_sec > 0 else None,
        "frame_count": frame_count,
        "video_codec": video_codec,
        "has_audio": has_audio,
        "audio_codec": audio_codec,
        "audio_sample_rate": audio_sample_rate,
        "audio_channels": audio_channels,
        "bytes": len(data),
    }

    if separate or len(picked) == 1:
        quality = _SINGLE_FRAME_JPEG_QUALITY if len(picked) == 1 else JPEG_QUALITY
        out_frames = []
        for f in picked:
            img = f.image
            if max_px > 0 and max(img.size) > max_px:
                img = img.copy()
                img.thumbnail((max_px, max_px), Image.LANCZOS)
            out_frames.append(
                {
                    "data": _save_jpeg(img, quality),
                    "format": "jpeg",
                    "size": img.size,
                    "time_sec": f.time_sec,
                    "index": f.index,
                }
            )
        return {
            "meta": meta,
            "mode": "frames",
            "frames": out_frames,
        }

    fw, fh = picked[0].image.size
    sheet_max = max_px if max_px > 0 else DEFAULT_MAX_PX
    cols, rows, tile_w, tile_h = _choose_grid(len(picked), fw / fh if fh else 1.0, sheet_max, fw)
    canvas_w = cols * tile_w + (cols + 1) * _TILE_GAP
    canvas_h = rows * tile_h + (rows + 1) * _TILE_GAP
    canvas = Image.new("RGBA", (canvas_w, canvas_h), _BG_COLOR + (255,))
    draw = ImageDraw.Draw(canvas, "RGBA")
    font_size = max(11, min(18, tile_h // 14))
    font = _load_font(font_size)
    dur_for_fmt = duration_sec if duration_sec > 0 else (picked[-1].time_sec if picked else 0.0)

    for i, f in enumerate(picked):
        col = i % cols
        row = i // cols
        x = col * tile_w + (col + 1) * _TILE_GAP
        y = row * tile_h + (row + 1) * _TILE_GAP
        tile = f.image
        if tile.size != (tile_w, tile_h):
            tile = tile.resize((tile_w, tile_h), Image.LANCZOS)
        canvas.paste(tile.convert("RGBA"), (x, y))

        label = _format_ts(f.time_sec, dur_for_fmt, f.index)
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        pad_x, pad_y = 5, 3
        lx, ly = x + 4, y + 4
        draw.rounded_rectangle(
            (lx, ly, lx + tw + pad_x * 2, ly + th + pad_y * 2),
            radius=4,
            fill=(0, 0, 0, 185),
        )
        draw.text((lx + pad_x - bbox[0], ly + pad_y - bbox[1]), label, font=font, fill=(255, 255, 255, 255))

    sheet_bytes = _save_jpeg(canvas, JPEG_QUALITY)
    return {
        "meta": meta,
        "mode": "sheet",
        "grid": (cols, rows),
        "data": sheet_bytes,
        "format": "jpeg",
        "size": canvas.size,
        "timestamps": [(f.time_sec, f.index) for f in picked],
    }


def format_video_summary(
    asset_id: str,
    result: dict[str, Any],
    region: list[float] | None = None,
    *,
    include_hint: bool = True,
) -> str:
    meta = result["meta"]
    facts: list[str] = []
    if meta.get("width") and meta.get("height"):
        facts.append(f"{meta['width']}x{meta['height']}")
    if meta.get("duration_sec") is not None:
        facts.append(f"{meta['duration_sec']:.2f}s")
    if meta.get("fps") is not None:
        facts.append(f"{meta['fps']:g}fps")
    if meta.get("frame_count") is not None:
        facts.append(f"{meta['frame_count']} frames")
    if meta.get("video_codec"):
        facts.append(str(meta["video_codec"]))
    if meta.get("has_audio"):
        audio_parts = ["audio"]
        if meta.get("audio_codec"):
            audio_parts.append(str(meta["audio_codec"]))
        if meta.get("audio_sample_rate"):
            audio_parts.append(f"{meta['audio_sample_rate']}Hz")
        facts.append(" ".join(audio_parts))
    else:
        facts.append("no audio")

    head = f"asset {asset_id} (video: {', '.join(facts)})"
    region_note = f", region {region}" if region is not None else ""
    dur = meta.get("duration_sec") or 0.0

    if result["mode"] == "sheet":
        cols, rows = result["grid"]
        w, h = result["size"]
        ts = result["timestamps"]
        span = ""
        if ts:
            first_lbl = _format_ts(ts[0][0], dur, ts[0][1])
            last_lbl = _format_ts(ts[-1][0], dur, ts[-1][1])
            span = f" from {first_lbl} to {last_lbl}"
        body = (
            f"{head}: {len(ts)}-frame contact sheet ({cols}x{rows}{span}{region_note}, "
            f"read left-to-right, top-to-bottom; sent at {w}x{h})."
        )
    else:
        frames = result["frames"]
        if len(frames) == 1:
            f0 = frames[0]
            lbl = _format_ts(f0["time_sec"], dur, f0["index"])
            w, h = f0["size"]
            body = f"{head}: frame at {lbl}{region_note}, sent at {w}x{h}."
        else:
            first_lbl = _format_ts(frames[0]["time_sec"], dur, frames[0]["index"])
            last_lbl = _format_ts(frames[-1]["time_sec"], dur, frames[-1]["index"])
            body = (
                f"{head}: {len(frames)} separate frame(s) from {first_lbl} to {last_lbl}{region_note}."
            )

    if include_hint:
        body += (
            f" To zoom in on a moment or detail, call view_asset('{asset_id}', "
            "start_sec=..., end_sec=..., frames=..., separate=True) and/or region=[left, top, right, bottom]."
        )
    return body
