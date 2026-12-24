"""NativeBackend: JobBackend implementation for node types that need no
external model/GPU backend at all -- pure server-side computation (e.g. image
compositing with Pillow). Mirrors api_backend.py's shape: NativeBackend
handles the JobBackend plumbing (in-memory result cache, since the work is
synchronous from the caller's point of view -- submit() already has the full
result by the time it returns a job id), concrete subclasses implement just
the actual computation via `compute()`, which runs in a worker thread.

Unlike ComfyUIBackend, there's no workflow_json/param_mapping indirection --
resolve_node_inputs (worker/tasks.py) already hands submit() a flat dict keyed
by the node type's own param_schema field names, so `compute()` reads `inputs`
directly by those names.
"""
import asyncio
import base64
import fractions
import logging
import math
import os
import shutil
import subprocess
import tempfile
import uuid
from io import BytesIO
from typing import Any

import numpy as np
from PIL import Image, ImageChops, ImageFilter, ImageOps

from app.core.job_backend import AssetRef, CapacityInfo, JobStatus

logger = logging.getLogger(__name__)

# In-memory result cache for the lifetime of the worker process -- same
# reasoning as api_backend.py's _RESULTS/_ERRORS.
_RESULTS: dict[str, list[AssetRef]] = {}
_ERRORS: dict[str, str] = {}

# How many native nodes compute at once. Each may hold several full-size
# pictures or a whole mesh in memory, so a batch must not start all together.
_COMPUTE_SLOTS = asyncio.Semaphore(3)


class NativeBackend:
    async def submit(self, execution_config: dict, inputs: dict[str, Any]) -> str:
        job_id = str(uuid.uuid4())
        try:
            assets = await self._run(execution_config, inputs)
            _RESULTS[job_id] = assets
        except Exception as exc:
            _ERRORS[job_id] = str(exc)
        return job_id

    async def status(self, job_id: str) -> JobStatus:
        if job_id in _ERRORS:
            return JobStatus.error
        if job_id in _RESULTS:
            return JobStatus.done
        return JobStatus.pending

    async def error_detail(self, job_id: str) -> str | None:
        return _ERRORS.get(job_id)

    async def result(self, job_id: str) -> list[AssetRef]:
        return _RESULTS.pop(job_id, [])

    async def capacity(self) -> CapacityInfo:
        return CapacityInfo(is_alive=True, queue_length=0, max_queue_length=None)

    async def cancel(self, job_id: str) -> None:
        _RESULTS.pop(job_id, None)
        _ERRORS.pop(job_id, None)

    async def _run(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        """Runs `compute` in a worker thread, so a heavy node doesn't stop the
        whole site. Override this instead only for a node that itself awaits."""
        async with _COMPUTE_SLOTS:
            return await asyncio.to_thread(self.compute, execution_config, inputs)

    def compute(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        """The node's work, plain blocking code. Runs outside the event loop:
        no database session, no asyncio objects in here."""
        raise NotImplementedError


class ChartComposer:
    """Pure image-composition logic for a 4-head/4-body reference chart --
    no JobBackend/async concerns here, just PIL, so it's independently
    testable/reusable without going through the JobBackend plumbing.

    Layout: one row of 4 head cells on top, one row of 4 body cells below,
    stacked into canvas_width x canvas_height. head_height_factor scales the
    head row's height relative to cell width (1.0 = square head cells); the
    body row absorbs whatever height is left. Mirrors the math a hand-built
    ComfyUI chart-assembly workflow used (PrimitiveInt width/height,
    ComfyMathExpression for cell size) -- see the reference workflow this was
    modeled on.
    """

    def __init__(self, canvas_width: int, canvas_height: int, head_height_factor: float = 1.0):
        self.canvas_width = canvas_width
        self.canvas_height = canvas_height
        self.cell_width = canvas_width // 4
        self.head_height = round(self.cell_width * head_height_factor)
        self.body_height = canvas_height - self.head_height

    @staticmethod
    def _cover_crop(img: Image.Image, width: int, height: int) -> Image.Image:
        """Scale to fully cover (width, height), then center-crop the overflow --
        same fit as ComfyUI's ImageScale node with crop="center"."""
        src_w, src_h = img.size
        scale = max(width / src_w, height / src_h)
        new_w, new_h = max(1, round(src_w * scale)), max(1, round(src_h * scale))
        resized = img.resize((new_w, new_h), Image.LANCZOS)
        left = (new_w - width) // 2
        top = (new_h - height) // 2
        return resized.crop((left, top, left + width, top + height))

    def _band(self, images: list[Image.Image], height: int) -> Image.Image:
        band = Image.new("RGB", (self.canvas_width, height), "white")
        for i, img in enumerate(images):
            cell = self._cover_crop(img, self.cell_width, height)
            band.paste(cell, (i * self.cell_width, 0))
        return band

    def compose(self, heads: list[Image.Image], bodies: list[Image.Image]) -> Image.Image:
        top = self._band(heads, self.head_height)
        bottom = self._band(bodies, self.body_height)
        canvas = Image.new("RGB", (self.canvas_width, self.canvas_height), "white")
        canvas.paste(top, (0, 0))
        canvas.paste(bottom, (0, self.head_height))
        return canvas


class CharacterChartBackend(NativeBackend):
    def compute(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        width = int(inputs.get("width", 7680))
        height = int(inputs.get("height", 4320))
        head_height_factor = float(inputs.get("head_height_factor", 1.0))

        heads = [Image.open(BytesIO(inputs[f"head_{i}"])).convert("RGB") for i in range(1, 5)]
        bodies = [Image.open(BytesIO(inputs[f"body_{i}"])).convert("RGB") for i in range(1, 5)]

        composer = ChartComposer(width, height, head_height_factor)
        canvas = composer.compose(heads, bodies)

        buf = BytesIO()
        canvas.save(buf, format="PNG")
        return [AssetRef(data=buf.getvalue(), mime_type="image/png", kind="image")]


class CropBackend(NativeBackend):
    def compute(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        image = Image.open(BytesIO(inputs["image"])).convert("RGB")
        x = int(inputs.get("crop_x", 0))
        y = int(inputs.get("crop_y", 0))
        width = int(inputs.get("crop_width", image.width))
        height = int(inputs.get("crop_height", image.height))
        cropped = image.crop((x, y, x + width, y + height))

        buf = BytesIO()
        cropped.save(buf, format="PNG")
        return [AssetRef(data=buf.getvalue(), mime_type="image/png", kind="image",
                         crop_frame=(x/image.width, y/image.height, width/image.width, height/image.height))]


# How ResizeBackend reads its single "size" number.
RESIZE_MODES = ("long side (px)", "short side (px)", "width (px)", "height (px)", "scale (%)", "megapixels")
DEFAULT_RESIZE_SHARPEN = 40.0
_RESIZE_MAX_PIXELS = 100_000_000


def resize_target(width: int, height: int, mode: str, size: float) -> tuple[int, int]:
    """The output size for `mode`/`size`, aspect ratio always kept."""
    if size <= 0:
        raise ValueError("Size must be greater than 0")
    scales = {
        "long side (px)": lambda: size / max(width, height),
        "short side (px)": lambda: size / min(width, height),
        "width (px)": lambda: size / width,
        "height (px)": lambda: size / height,
        "scale (%)": lambda: size / 100.0,
        "megapixels": lambda: math.sqrt(size * 1_000_000 / (width * height)),
    }
    if mode not in scales:
        raise ValueError(f"Unknown resize mode: {mode!r}")
    scale = scales[mode]()
    target = max(1, round(width * scale)), max(1, round(height * scale))
    if target[0] * target[1] > _RESIZE_MAX_PIXELS:
        raise ValueError(f"Result would be {target[0]}x{target[1]}, over the {_RESIZE_MAX_PIXELS // 1_000_000} MP limit")
    return target


def resize_image(image: Image.Image, target: tuple[int, int], sharpen: float = 0.0) -> Image.Image:
    """Lanczos (Pillow widens its support when shrinking, so it antialiases),
    plus a small-radius unsharp mask after a downscale to win back the
    crispness of fine detail. `sharpen` is that mask's percent, 0 = off.

    With alpha, edges come from Pillow's premultiplied resize (no fringes), but
    fully transparent pixels keep their colour: here transparency is also how a
    painted mask is stored (native.mask), and premultiplying alone blacks out
    what is under it.
    """
    if target == image.size:
        return image
    shrinking = target[0] * target[1] < image.width * image.height

    def scale(img: Image.Image) -> Image.Image:
        out = img.resize(target, Image.LANCZOS)
        if shrinking and sharpen > 0:
            out = out.filter(ImageFilter.UnsharpMask(radius=0.6, percent=round(sharpen), threshold=0))
        return out

    if "A" not in image.getbands():
        return scale(image)
    color_mode = image.mode[:-1]
    alpha = image.getchannel("A").resize(target, Image.LANCZOS)
    premultiplied = image.resize(target, Image.LANCZOS).convert(color_mode)
    straight = image.convert(color_mode).resize(target, Image.LANCZOS)
    color = Image.composite(premultiplied, straight, alpha.point(lambda a: 255 if a else 0))
    if shrinking and sharpen > 0:
        color = color.filter(ImageFilter.UnsharpMask(radius=0.6, percent=round(sharpen), threshold=0))
    color.putalpha(alpha)
    return color


class ResizeBackend(NativeBackend):
    def compute(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        source = Image.open(BytesIO(inputs["image"]))
        icc_profile = source.info.get("icc_profile")
        image = ImageOps.exif_transpose(source)
        if image.mode not in ("RGB", "RGBA", "L", "LA"):
            has_alpha = "A" in image.getbands() or "transparency" in image.info
            image = image.convert("RGBA" if has_alpha else "RGB")
            icc_profile = None  # described the colour space we just left

        target = resize_target(image.width, image.height,
                               inputs.get("mode", RESIZE_MODES[0]), float(inputs.get("size", 1024)))
        result = resize_image(image, target, float(inputs.get("sharpen", DEFAULT_RESIZE_SHARPEN)))

        buf = BytesIO()
        result.save(buf, format="PNG", icc_profile=icc_profile)
        return [AssetRef(data=buf.getvalue(), mime_type="image/png", kind="image")]


# Smallest margin kept around the painted region when windowing the work
# below -- enough for a resampling filter's support to fall outside every
# pixel the mask actually uses.
_WINDOW_PAD = 4

# The seam softening an untouched node runs with. node_types.py's
# "transplant" entry declares it as that field's schema default -- which is
# what the param form shows and what the editor previews -- so the value the
# user sees and the value a never-edited node actually runs with are one
# constant, not two that can drift.
DEFAULT_TRANSPLANT_FEATHER = 4.0


def transplant(target: Image.Image, source: Image.Image, mask: Image.Image, feather: float = 0.0) -> Image.Image:
    """Paste the masked region of `source` into `target` at the same
    coordinates, softening the seam by `feather` pixels.

    Pure image logic, split out of TransplantBackend the same way ChartComposer
    is split out of CharacterChartBackend. `mask` is an "L" image the size of
    `target` (white = take this from source); `target` is mutated in place and
    returned -- callers here always own a freshly-opened copy, and a full-frame
    .copy() of a 4K RGB image is 25 MB this box would rather not spend.

    Everything except the mask upscale is windowed to the painted region's
    bounding box: on a memory-tight box a "transfer the head" edit shouldn't
    cost a full-frame resize of a source image that may be much larger than
    the area actually being used (see memory/memory_tight_box_array_scale.md).
    The window is padded by 3*feather (never less than _WINDOW_PAD) so the
    blur inside it matches what a whole-image blur would have produced --
    beyond 3 sigma a Gaussian contributes nothing, and the mask is empty out
    there anyway. The same padding keeps the resampling filter's edge
    clamping away from any pixel the mask actually uses.
    """
    bbox = mask.getbbox()
    if bbox is None:
        return target

    pad = max(_WINDOW_PAD, int(round(feather * 3)))
    left = max(0, bbox[0] - pad)
    top = max(0, bbox[1] - pad)
    right = min(target.width, bbox[2] + pad)
    bottom = min(target.height, bbox[3] + pad)
    if right <= left or bottom <= top:
        return target
    window = (right - left, bottom - top)

    # Scale only the part of the source this window needs, via resize()'s own
    # `box` (a *float* region in source coordinates) rather than crop-then-
    # resize. The difference matters: an integer crop first would land the
    # resample grid up to a pixel away from where resizing the whole source
    # puts it, and a sub-pixel shift is exactly what "transfer the fine
    # detail I lost" cannot afford. With `box` the window is resampled on the
    # full image's grid, so the result matches a whole-image resize.
    scale_x = source.width / target.width
    scale_y = source.height / target.height
    if (scale_x, scale_y) == (1.0, 1.0):
        patch = source.crop((left, top, right, bottom))
    else:
        patch = source.resize(window, Image.LANCZOS, box=(left * scale_x, top * scale_y, right * scale_x, bottom * scale_y))

    window_mask = mask.crop((left, top, right, bottom))
    if feather > 0:
        window_mask = window_mask.filter(ImageFilter.GaussianBlur(feather))

    target.paste(patch, (left, top), window_mask)
    return target


class TransplantBackend(NativeBackend):
    """Two images in, one out: keeps `target` everywhere except the painted
    region, which is taken from `source` at the same coordinates.

    The use case is a regenerated image that got a pose right but lost detail
    somewhere it wasn't supposed to change -- paint over that area and the
    earlier image's version of it comes back. The frontend editor
    (TransplantPreview.tsx) stacks the two as layers and paints holes in the
    top one, so what's painted is literally what shows through.

    transplant_png is a params-stored bilevel PNG, not a slot -- same storage
    and same small capped resolution as native.mask's mask_png (see
    MaskBackend), nearest-neighbor-upscaled back to the target's real size so
    a painted edge stays an edge; transplant_feather then softens it
    deliberately, by a stated number of pixels, rather than inheriting
    whatever gradient an interpolated upscale happened to leave.
    """

    def compute(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        target = Image.open(BytesIO(inputs["target"])).convert("RGB")
        mask_png = inputs.get("transplant_png")

        if mask_png:
            source = Image.open(BytesIO(inputs["source"])).convert("RGB")
            mask = Image.open(BytesIO(base64.b64decode(mask_png))).convert("L")
            if mask.size != target.size:
                mask = mask.resize(target.size, Image.NEAREST)
            # Repeated here rather than read from the registry's `defaults`,
            # which resolve_node_inputs only applies to fixed image fields --
            # same as CharacterChartBackend's width/height. An explicit 0
            # (hard edge) has to survive, so this can't be an `or`.
            feather = inputs.get("transplant_feather")
            result = transplant(target, source, mask, DEFAULT_TRANSPLANT_FEATHER if feather is None else float(feather))
        else:
            # Nothing painted yet: pass the target through unchanged rather
            # than failing, so the node is runnable before it's been edited
            # (same posture as MaskBackend's empty-mask branch).
            result = target

        buf = BytesIO()
        result.save(buf, format="PNG")
        return [AssetRef(data=buf.getvalue(), mime_type="image/png", kind="image")]


class MaskBackend(NativeBackend):
    """Outputs the painted mask itself -- a single-channel grayscale PNG,
    kind="mask" -- rather than the source image with the mask baked into its
    alpha channel. Same AssetKind.mask convention comfyui_backend.py's
    MaskToImage detection produces for a SAM3-style generated mask (see the
    "get mask as its own asset" design thread), so a hand-painted mask and a
    model-generated one are indistinguishable to every downstream consumer:
    both round-trip through LoadImage -> ImageToMask(channel=red) the same
    way (ComfyUI's LoadImage always expands a grayscale file back to R=G=B).

    mask_png (params, not a slot -- see node_types.py's "mask" entry) is a
    frontend-painted bilevel PNG capped at a small resolution regardless of
    the source image's real size (see MaskPreview.tsx); nearest-neighbor
    resize back up to the source size keeps its edges hard rather than
    introducing gradient values a painted mask never had. Painted (white)
    pixels are the masked region -- same polarity MaskToImage itself uses
    (mask value 1 -> white), so no inversion is needed on the way out.

    Used to bake into the source's alpha channel instead, matching ComfyUI's
    own clipspace-painted-masked convention -- dropped once every downstream
    consumer in this app moved to consuming a real mask asset instead of a
    pre-composited RGBA file."""

    def compute(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        image = Image.open(BytesIO(inputs["image"]))
        mask_png = inputs.get("mask_png")
        if mask_png:
            mask = Image.open(BytesIO(base64.b64decode(mask_png))).convert("L")
            if mask.size != image.size:
                mask = mask.resize(image.size, Image.NEAREST)
        else:
            mask = Image.new("L", image.size, 0)

        buf = BytesIO()
        mask.save(buf, format="PNG")
        return [AssetRef(data=buf.getvalue(), mime_type="image/png", kind="mask")]


class MergeMaskBackend(NativeBackend):
    """Union (OR) of two mask images into one -- e.g. combining a SAM3-detected
    mask with a hand-painted native.mask, or two separate detections, into a
    single mask a downstream inpaint/mask-consuming step can use. Same
    AssetKind.mask output convention as MaskBackend (single-channel grayscale
    PNG, lit/white = masked region), so the result is interchangeable with any
    other mask asset everywhere downstream.

    Both slots are plain "image" fields (like crop's/transplant's own image
    slots), not mask_png/layer_mask params -- unlike MaskBackend/
    TransplantBackend, there's nothing painted in this node's own editor:
    mask_a/mask_b are existing mask assets already sitting in other grid
    cells, so they arrive already at full resolution and just need combining,
    not upscaling from a small painted canvas.
    """

    def compute(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        mask_a = Image.open(BytesIO(inputs["mask_a"])).convert("L")
        mask_b = Image.open(BytesIO(inputs["mask_b"])).convert("L")
        if mask_b.size != mask_a.size:
            # Nearest-neighbor, same reasoning as MaskBackend's own resize:
            # a mask is bilevel, an interpolated resize would introduce
            # gradient values along the edge that were never actually there.
            mask_b = mask_b.resize(mask_a.size, Image.NEAREST)
        merged = ImageChops.lighter(mask_a, mask_b)

        buf = BytesIO()
        merged.save(buf, format="PNG")
        return [AssetRef(data=buf.getvalue(), mime_type="image/png", kind="mask")]


def _label_components(fg: np.ndarray) -> list[np.ndarray]:
    """Splits a boolean foreground array into its 8-connected components, one
    boolean array per component (same shape as `fg`, True only where that
    component's own pixels are).

    No scipy/opencv in this project (see requirements.txt) so there's no
    `ndimage.label` to reach for -- this is a plain iterative flood fill
    (explicit stack, not recursion, to avoid Python's recursion limit on a
    large blob) seeded from each not-yet-visited foreground pixel. Its cost
    is O(number of foreground pixels) total, each visited once, regardless of
    the full image's size or the component's shape -- unlike a distance-
    transform/dilation-based labeling scheme, whose cost tracks a component's
    *diameter* against the *whole* array on every pass. A painted mask's
    foreground is normally a small fraction of the canvas, which is the case
    this bound is actually good for.
    """
    visited = np.zeros_like(fg, dtype=bool)
    h, w = fg.shape
    components: list[np.ndarray] = []
    ys, xs = np.nonzero(fg)
    for sy, sx in zip(ys.tolist(), xs.tolist()):
        if visited[sy, sx]:
            continue
        stack = [(sy, sx)]
        visited[sy, sx] = True
        coords: list[tuple[int, int]] = []
        while stack:
            y, x = stack.pop()
            coords.append((y, x))
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    if dy == 0 and dx == 0:
                        continue
                    ny, nx = y + dy, x + dx
                    if 0 <= ny < h and 0 <= nx < w and fg[ny, nx] and not visited[ny, nx]:
                        visited[ny, nx] = True
                        stack.append((ny, nx))
        comp = np.zeros_like(fg)
        comp_ys, comp_xs = zip(*coords)
        comp[list(comp_ys), list(comp_xs)] = True
        components.append(comp)
    return components


def _dilate_square(fg: np.ndarray, radius: int) -> np.ndarray:
    """True where any pixel within `radius` (a square window, cut off at the
    image edge) is True. Pixel for pixel Pillow's MaxFilter(2*radius+1), but
    MaxFilter holds the GIL for its whole run -- seconds on a large mask, with
    the site frozen -- and slows down with the radius; this does neither."""
    for _ in range(2):  # rows, then (transposed) columns
        n = fg.shape[1]
        sums = np.zeros((fg.shape[0], n + 1), dtype=np.int32)
        np.cumsum(fg, axis=1, out=sums[:, 1:])
        at = np.arange(n)
        fg = (sums[:, np.minimum(at + radius + 1, n)] > sums[:, np.maximum(at - radius, 0)]).T
    return fg


def _scale_component(component: np.ndarray, factor: float) -> np.ndarray:
    """Grows (factor>1) or shrinks (factor<1) one connected component by
    dilating/eroding it locally from its own boundary -- not the original
    (2026-08-22) design, which scaled every pixel radially away from the
    component's mass centroid in proportion to that pixel's own distance
    from it. For a convex, roughly centroid-symmetric blob the two are
    indistinguishable. For a concave/L ("Г") shape they aren't: the
    centroid sits off in the shape's corner, so a point far from it (the
    tip of a Г's stick) gets dragged a large absolute distance along the
    centroid->tip ray -- it visibly *moves* instead of the stroke just
    thickening in place (2026-09-18 bug report). Dilation/erosion has no
    such displacement: every boundary pixel grows outward by exactly
    `radius`, everywhere, regardless of the shape's convexity.

    `radius` is derived from the component's own *equivalent-area* radius
    (sqrt(area / pi)) so scale_percent keeps the old design's proportional
    intent -- percent=100 still doubles a circular blob's radius either
    way -- rather than a fixed pixel amount that would grow a large and a
    tiny blob by the same absolute width. It's a same-order-of-magnitude
    stand-in for non-circular shapes, not an exact one.

    Windowed to the component's own bbox padded by `radius`, same
    windowing discipline `transplant()` uses above -- a paint-mask edit
    shouldn't cost a full-frame array op when only a small region actually
    changes (memory/memory_tight_box_array_scale.md). Implemented via
    `_dilate_square` (a square, not circular, structuring element) since
    this project has no scipy/opencv for a true Euclidean distance
    transform -- same accepted-approximation spirit as every other mask
    resize in this module already being nearest-neighbor, not bilinear.
    """
    ys, xs = np.nonzero(component)
    if ys.size == 0:
        return component
    area = int(ys.size)
    equiv_radius = math.sqrt(area / math.pi)
    delta = equiv_radius * (factor - 1.0)
    radius = int(round(abs(delta)))
    if radius == 0:
        return component.copy()

    h, w = component.shape
    top = max(0, int(ys.min()) - radius)
    bottom = min(h, int(ys.max()) + radius + 1)
    left = max(0, int(xs.min()) - radius)
    right = min(w, int(xs.max()) + radius + 1)
    window = component[top:bottom, left:right]

    # Shrinking the shape is growing its background.
    grown = _dilate_square(window, radius) if delta > 0 else ~_dilate_square(~window, radius)

    out = np.zeros_like(component)
    out[top:bottom, left:right] = grown
    return out


class ScaleMaskBackend(NativeBackend):
    """Grows (or, for a negative percent, shrinks) a mask's painted region,
    each connected component (8-connectivity, via `_label_components`)
    independently of every other one in the same mask -- so a mask with two
    disjoint blobs grows each blob on its own, not from one shared point.

    Each component grows via local dilation/erosion from its own boundary
    (`_scale_component`), by a radius derived from that component's own
    size so scale_percent keeps a proportional "N% bigger" meaning rather
    than a fixed pixel amount. This replaced (2026-09-18) an earlier design
    that scaled every pixel radially away from the component's mass
    centroid -- deliberately chosen (2026-08-22) over a uniform-dilation
    "grow_mask" design at the time, but that centroid scale displaces any
    concave/L-shaped ("Г") region instead of just thickening it in place
    (off-centroid mass pulls the centroid away from the shape's far end,
    which then gets dragged toward/away from it) -- see `_scale_component`'s
    own docstring for the full story. Local dilation has no such
    displacement and still satisfies the original per-component-independent
    requirement.

    scale_percent=25 means factor 1.25 (each component's own equivalent-area
    radius grows 25%); -25 means factor 0.75. Same single-channel "L",
    lit/white=masked-region convention and kind="mask" output as MaskBackend/
    MergeMaskBackend, so the result is interchangeable with any other mask
    asset everywhere downstream.
    """

    def compute(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        mask = Image.open(BytesIO(inputs["mask"])).convert("L")
        percent = float(inputs.get("scale_percent", 0.0))
        factor = 1.0 + percent / 100.0

        arr = np.asarray(mask) > 127
        if arr.any() and abs(factor - 1.0) > 1e-9:
            out = np.zeros_like(arr)
            for component in _label_components(arr):
                out |= _scale_component(component, factor)
            arr = out

        result = Image.fromarray((arr.astype(np.uint8) * 255), mode="L")
        buf = BytesIO()
        result.save(buf, format="PNG")
        return [AssetRef(data=buf.getvalue(), mime_type="image/png", kind="mask")]


def find_ffmpeg_binary() -> str | None:
    candidate = shutil.which("ffmpeg")
    if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    for path in (
        "/usr/lib/jellyfin-ffmpeg/ffmpeg",
        "/usr/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
    ):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def trim_video_frames(video_data: bytes, start_frame: int, end_frame: int) -> bytes:
    """Trim an input video between start_frame and end_frame (inclusive).
    end_frame=0 means trim until the end of the video.
    Re-encodes video frames via libx264 with faststart and proper timestamps,
    and preserves audio if present.
    """
    import av

    in_buf = BytesIO(video_data)
    with av.open(in_buf) as in_c:
        if not in_c.streams.video:
            raise ValueError("No video stream found in input")

        in_v = in_c.streams.video[0]
        rate = in_v.average_rate or in_v.base_rate or 24
        fps_float = float(rate)
        if fps_float <= 0:
            fps_float = 24.0
        fps_int = int(round(fps_float))
        has_audio = bool(in_c.streams.audio)

    start_sec = max(0.0, start_frame / fps_float)
    duration_sec = ((end_frame - start_frame + 1) / fps_float) if end_frame > 0 else None

    # First attempt: FFmpeg binary for exact A/V sync and container interleaving
    ffmpeg_bin = find_ffmpeg_binary()
    if ffmpeg_bin:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf_in:
            in_path = tf_in.name
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf_out:
            out_path = tf_out.name

        try:
            with open(in_path, "wb") as f:
                f.write(video_data)

            cmd = [ffmpeg_bin, "-y"]
            if start_sec > 0:
                cmd.extend(["-ss", f"{start_sec:.6f}"])
            if duration_sec is not None and duration_sec > 0:
                cmd.extend(["-t", f"{duration_sec:.6f}"])
            cmd.extend(["-i", in_path])
            cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p"])
            if has_audio:
                cmd.extend(["-c:a", "aac"])
            else:
                cmd.append("-an")
            cmd.extend(["-movflags", "+faststart", out_path])

            res = subprocess.run(cmd, capture_output=True)
            if res.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                with open(out_path, "rb") as f:
                    return f.read()
            else:
                logger.warning("FFmpeg command failed (%s): %s", res.returncode, res.stderr.decode(errors="replace")[-500:])
        except Exception as exc:
            logger.warning("FFmpeg execution error: %s, falling back to PyAV", exc)
        finally:
            for p in (in_path, out_path):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    # Fallback: PyAV in-process trimming with explicit frame time base and sequential PTS
    with av.open(BytesIO(video_data)) as in_c:
        in_v = in_c.streams.video[0]
        raw_w = in_v.codec_context.width or in_v.width or 0
        raw_h = in_v.codec_context.height or in_v.height or 0
        width = raw_w - (raw_w % 2)
        height = raw_h - (raw_h % 2)

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf:
            tmp_path = tf.name

        try:
            with av.open(tmp_path, mode="w", format="mp4", options={"movflags": "faststart"}) as out_c:
                out_v = out_c.add_stream("libx264", rate=rate)
                out_v.width = width
                out_v.height = height
                out_v.pix_fmt = "yuv420p"
                out_v.options = {"bf": "0"}

                f_idx = 0
                written = 0
                for frame in in_c.decode(video=0):
                    if f_idx >= start_frame and (end_frame <= 0 or f_idx <= end_frame):
                        conv = frame.reformat(width=width, height=height, format="yuv420p")
                        conv.time_base = fractions.Fraction(1, fps_int)
                        conv.pts = written
                        written += 1
                        for packet in out_v.encode(conv):
                            out_c.mux(packet)
                    f_idx += 1
                    if end_frame > 0 and f_idx > end_frame:
                        break

                for packet in out_v.encode():
                    out_c.mux(packet)

                if written == 0:
                    raise ValueError(f"No frames fell in range [{start_frame}, {end_frame}]. Total input frames: {f_idx}")

            with open(tmp_path, "rb") as f:
                return f.read()
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass


class VideoTrimBackend(NativeBackend):
    def compute(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        video_data = inputs.get("video")
        if not video_data or not isinstance(video_data, (bytes, bytearray)):
            raise ValueError("video input is required and must be non-empty bytes")

        start_frame = max(0, int(inputs.get("start_frame", 0)))
        end_frame = int(inputs.get("end_frame", 0))

        if end_frame > 0 and end_frame < start_frame:
            raise ValueError(f"end_frame ({end_frame}) cannot be less than start_frame ({start_frame})")

        trimmed = trim_video_frames(video_data, start_frame, end_frame)
        return [AssetRef(data=trimmed, mime_type="video/mp4", kind="video")]


def extract_video_frame(video_data: bytes, frame_index: int = 0) -> bytes:
    """Extract a single frame from video at frame_index (0-based) and return as lossless PNG."""
    import av

    frame_index = max(0, int(frame_index))
    in_buf = BytesIO(video_data)
    with av.open(in_buf) as in_c:
        if not in_c.streams.video:
            raise ValueError("No video stream found in input")

        picked_frame = None
        for idx, frame in enumerate(in_c.decode(video=0)):
            picked_frame = frame
            if idx == frame_index:
                break

        if picked_frame is None:
            raise ValueError("No frames could be decoded from video")

        img = picked_frame.to_image(threads=1)  # no leftover thread pool, see child_process.py
        out_buf = BytesIO()
        img.save(out_buf, format="PNG")
        return out_buf.getvalue()


class VideoExtractFrameBackend(NativeBackend):
    def compute(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        video_data = inputs.get("video")
        if not video_data or not isinstance(video_data, (bytes, bytearray)):
            raise ValueError("video input is required and must be non-empty bytes")

        frame_index = max(0, int(inputs.get("frame_index", 0)))
        png_bytes = extract_video_frame(video_data, frame_index)
        return [AssetRef(data=png_bytes, mime_type="image/png", kind="image")]


class ConvertMeshBackend(NativeBackend):
    """Format-to-format for 3D files. The input format is read from the bytes
    of the asset to the left, the output is the node's `format` setting; a pair
    that can't be done is an error, not a silent copy (core/stl_convert.py)."""

    def compute(self, execution_config: dict, inputs: dict[str, Any]) -> list[AssetRef]:
        from app.core.stl_convert import convert_mesh

        data = inputs.get("mesh")
        if not data or not isinstance(data, (bytes, bytearray)):
            raise ValueError("A 3D file is required on the left of this node")
        out, mime, kind = convert_mesh(bytes(data), str(inputs.get("format") or "glb"))
        return [AssetRef(data=out, mime_type=mime, kind=kind)]
