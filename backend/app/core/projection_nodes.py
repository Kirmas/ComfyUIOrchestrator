"""Orchestrator-native endpoints of a model-independent material-edit workflow."""

import asyncio
import base64
import zlib
from io import BytesIO

from PIL import Image, ImageChops

from app.core.job_backend import AssetRef
from app.core.mesh_projection import dimensions, read_frame, renderer
from app.core.native_backend import NativeBackend
from app.core.node_metadata import PROJECTION
from app.core.projection_mesh import CHANNELS, png

DEFAULT_CHANNELS = ["base_color", "metallic", "roughness", "normal"]
IMAGE_SLOTS = ("image", "image_2", "image_3", "image_4", "image_5", "image_6")
FULL_FRAME = (0, 0, 1, 1)


def _selection(config):
    channels = list(dict.fromkeys(config.get("channels", DEFAULT_CHANNELS)))
    if not channels or any(ch not in {*CHANNELS, "mask"} for ch in channels):
        raise ValueError("Select at least one supported material channel or mask")
    return channels


def _render(data, config, width, height):
    size = dimensions(width, height)
    channels = _selection(config)
    hidden = config.get("hidden", [])
    results = []
    with renderer(data) as engine:
        camera = engine.setup(config.get("camera"), hidden, width / height)
        for ch in channels:
            fbo, ids, depth = engine.capture(size, "base_color" if ch == "mask" else ch)
            picture = read_frame(fbo)
            if ch == "mask":
                silhouette = picture.getchannel("A")
                if painted := config.get("mask_png"):
                    mask = (
                        Image.open(BytesIO(base64.b64decode(painted)))
                        .convert("L")
                        .resize(size, Image.Resampling.NEAREST)
                    )
                    picture = ImageChops.multiply(mask, silhouette)
                else:
                    picture = silhouette
            fbo.release()
            ids.release()
            depth.release()
            value = {"camera": camera, "hidden": hidden, "size": list(size), "channel": ch}
            results.append(
                AssetRef(
                    png(picture),
                    "image/png",
                    "mask" if ch == "mask" else "image",
                    meta={"filename": ch + ".png"},
                    node_metadata={PROJECTION: value},
                    spatial_metadata=(PROJECTION,),
                )
            )
    return results


def preview(data, camera, hidden, aspect, channel):
    if channel not in {*CHANNELS, "shaded"} or not 1 / 256 <= aspect <= 256:
        raise ValueError("Invalid projection preview")
    size = (max(1, round(640 * min(aspect, 1))), max(1, round(640 * min(1 / aspect, 1))))
    with renderer(data) as engine:
        saved = engine.setup(camera, hidden, aspect)
        fbo, _, _ = engine.capture(
            size, "base_color" if channel == "shaded" else channel, channel == "shaded"
        )
        image = png(read_frame(fbo))
        ids = zlib.compress(read_frame(fbo, 1).tobytes())
    return {
        "camera": saved,
        "width": size[0],
        "height": size[1],
        "image": base64.b64encode(image).decode(),
        "faces": base64.b64encode(ids).decode(),
    }


def _record(records, choice, field):
    if not records:
        raise ValueError(f"{field}: missing mesh projection metadata. Use an image from Render Mesh Maps")
    if len(records) == 1:
        return records[0]
    if source := choice.get("source"):
        matches = [
            r
            for r in records
            if source in r["sources"] and ("frame" not in choice or choice["frame"] == r.get("frame"))
        ]
        if len(matches) == 1:
            return matches[0]
        raise ValueError(f"{field}: the selected projection changed. Choose its source again")
    # Templates often inherit both the material image and its paint mask.
    mask_slot = field == "Mask"
    candidates = [r for r in records if (r["value"]["channel"] == "mask") == mask_slot]
    if len(candidates) == 1:
        return candidates[0]
    raise ValueError(f"{field}: multiple projections. Choose the source view in Bake Mesh Maps settings")


def _bake(inputs, slot_metadata):
    settings = inputs.get("map_settings", {})
    mask = None
    mask_record = None
    if isinstance(inputs.get("mask"), bytes):
        mask = Image.open(BytesIO(inputs["mask"])).convert("L")
        records = slot_metadata.get("mask", {}).get(PROJECTION, [])
        if records:
            mask_record = _record(records, settings.get("mask", {}), "Mask")
    maps = [(field, inputs[field]) for field in IMAGE_SLOTS if isinstance(inputs.get(field), bytes)]
    if not maps:
        raise ValueError("Connect an edited material image to Bake Mesh Maps")
    texture_size = int(inputs.get("texture_size", 1024))
    dimensions(texture_size, texture_size)
    with renderer(inputs["mesh"]) as engine:
        for field, data in maps:
            choice = settings.get(field, {})
            record = _record(slot_metadata.get(field, {}).get(PROJECTION, []), choice, field)
            value = dict(record["value"])
            value["channel"] = choice.get("channel") or value["channel"]
            frame = record.get("frame", FULL_FRAME)
            if mask_record and mask_record["value"]["camera"] != value["camera"]:
                raise ValueError("The mask and material map have different cameras")
            mask_frame = mask_record.get("frame", FULL_FRAME) if mask_record else frame
            picture = Image.open(BytesIO(data))
            expected = value["camera"]["aspect"] * frame[2] / frame[3]
            if abs(picture.width - picture.height * expected) > max(1, expected):
                raise ValueError(
                    f"{field}: aspect ratio changed. Restore the framing or use the native Crop node"
                )
            engine.bake(picture, mask, value, frame, mask_frame, texture_size)
        return [AssetRef(engine.mesh.export(), "model/gltf-binary", "mesh", node_metadata={PROJECTION: None})]


class RenderMeshMaps(NativeBackend):
    glb_slots = ("mesh",)
    managed_metadata = (PROJECTION,)
    retryable = False

    async def _run(self, execution_config, inputs):
        if not inputs.get("mesh"):
            raise ValueError("Connect a mesh to Render Mesh Maps")
        return await asyncio.to_thread(
            _render,
            inputs["mesh"],
            inputs.get("projection", {}),
            int(inputs.get("width", 1024)),
            int(inputs.get("height", 1024)),
        )


class BakeMeshMaps(NativeBackend):
    glb_slots = ("mesh",)
    managed_metadata = (PROJECTION,)
    reads_node_metadata = True
    retryable = False

    async def _run(self, execution_config, inputs):
        if not inputs.get("mesh"):
            raise ValueError("Connect the target mesh to Bake Mesh Maps")
        return await asyncio.to_thread(_bake, inputs, execution_config.get("input_metadata", {}))
