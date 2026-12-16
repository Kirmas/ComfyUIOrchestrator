"""Run with PYTHONPATH=backend backend/.venv/bin/python scripts/test_mesh_projection.py."""

import unittest
from io import BytesIO

import numpy as np
from PIL import Image

from app.core.glb_patch import _join, _split
from app.core.glb_writer import write_glb
from app.core.job_backend import AssetRef
from app.core.node_metadata import KEY, PROJECTION, for_output, merge
from app.core.projection_mesh import ProjectionMesh, png
from app.core.projection_nodes import _record, _bake, _render, preview


def sheets():
    quads = []
    for name, r, z, color in [("coat", 1, 0, [0, 0, 1, 1]), ("sleeve", 0.45, 0.3, [1, 0, 0, 1])]:
        quads.append(
            {
                "name": name,
                "mode": 4,
                "positions": [[-r, -r, z], [r, -r, z], [r, r, z], [-r, r, z]],
                "color": color,
                "indices": [0, 1, 2, 0, 2, 3],
            }
        )
    doc, bin_data = _split(write_glb(quads))
    uv = np.array([[0, 1], [1, 1], [1, 0], [0, 0]], "<f4").tobytes()
    doc["bufferViews"].append({"buffer": 0, "byteOffset": len(bin_data), "byteLength": len(uv)})
    doc["accessors"].append(
        {"bufferView": len(doc["bufferViews"]) - 1, "componentType": 5126, "type": "VEC2", "count": 4}
    )
    for mesh in doc["meshes"]:
        mesh["primitives"][0]["attributes"]["TEXCOORD_0"] = len(doc["accessors"]) - 1
    bin_data.extend(uv)
    doc["buffers"][0]["byteLength"] = len(bin_data)
    return _join(doc, bin_data)


class ProjectionTest(unittest.TestCase):
    def test_foreground_blocks_projection(self):
        mesh = sheets()
        camera = {"eye": [0.15, 0.1, 3], "target": [0, 0, 0], "fov": 55}
        ref = _render(mesh, {"camera": camera, "channels": ["base_color"]}, 64, 64)[0]
        tags = for_output({}, ref, "source", (PROJECTION,))[KEY]
        edit = png(Image.new("RGB", (64, 64), "lime"))
        baked = ProjectionMesh(_bake({"mesh": mesh, "image": edit, "texture_size": 64}, {"image": tags})[0].data)
        self.assertEqual(baked.image(0, "base_color").getpixel((32, 32)), (0, 0, 255, 255))
        self.assertEqual(baked.image(1, "base_color").getpixel((32, 32)), (0, 255, 0, 255))

    def test_upscale_existing_map_before_projection(self):
        mesh = ProjectionMesh(sheets())
        mesh.write_image(0, "base_color", Image.new("RGBA", (16, 8), "blue"))
        data = mesh.export()
        ref = _render(data, {"channels": ["base_color"], "hidden": [[3, 4]]}, 96, 96)[0]
        tags = for_output({}, ref, "capture", (PROJECTION,))[KEY]
        for requested, expected in [(64, (64, 32)), (16, (16, 8))]:
            result = _bake({"mesh": data, "image": ref.data, "texture_size": requested}, {"image": tags})
            self.assertEqual(ProjectionMesh(result[0].data).image(0, "base_color").size, expected)

    def test_inherited_mask_and_material(self):
        material = {"value": {"channel": "base_color"}, "sources": ["color"]}
        mask = {"value": {"channel": "mask"}, "sources": ["mask"]}
        records = [mask, material]
        self.assertEqual(_record(records, {}, "image"), material)
        self.assertEqual(_record(records, {}, "Mask"), mask)
        self.assertEqual(_record(records, {"source": "mask"}, "image"), mask)

    def test_capture_edit_bake(self):
        mesh = sheets()
        visible = _render(mesh, {"channels": ["base_color"]}, 96, 96)[0]
        self.assertEqual(Image.open(BytesIO(visible.data)).getpixel((48, 48)), (255, 0, 0, 255))
        maps = _render(mesh, {"hidden": [[3, 4]]}, 96, 96)
        self.assertEqual(len(maps), 4)
        self.assertEqual(Image.open(BytesIO(maps[0].data)).getpixel((48, 48)), (0, 0, 255, 255))
        tags = for_output({}, maps[0], "first", (PROJECTION,))[KEY]
        # Through an unrelated workflow with two inputs/two outputs.
        inherited = merge([tags, tags, {"other": [{"sources": ["other"], "value": 42}]}])
        image_tags = for_output(inherited, AssetRef(b"", "image/png"), "edit", ())[KEY]
        mask = Image.new("L", (96, 96))
        mask.paste(255, (40, 40, 57, 57))
        result = _bake(
            {
                "mesh": mesh,
                "image": png(Image.new("RGB", (96, 96), "lime")),
                "mask": png(mask),
                "texture_size": 64,
            },
            {"image": image_tags},
        )[0]
        baked = ProjectionMesh(result.data)
        self.assertEqual(baked.image(0, "base_color").getpixel((32, 32)), (0, 255, 0, 255))
        self.assertEqual(baked.image(0, "base_color").getpixel((2, 2)), (0, 0, 255, 255))
        self.assertEqual(baked.image(1, "base_color").getpixel((0, 0)), (255, 0, 0, 255))
        self.assertEqual(set(for_output(image_tags, result, "baked", (PROJECTION,))[KEY]), {"other"})
        with self.assertRaisesRegex(ValueError, "missing mesh projection"):
            _bake({"mesh": mesh, "image": maps[0].data}, {})
        self.assertTrue(preview(mesh, None, [], 1, "shaded")["faces"])

    def test_packed_maps_and_crop(self):
        mesh = sheets()
        rough, metal = _render(mesh, {"channels": ["roughness", "metallic"], "hidden": [[3, 4]]}, 64, 64)
        tags = {}
        for key, m in [("image", rough), ("image_2", metal)]:
            inherited = for_output({}, m, key, (PROJECTION,))[KEY]
            crop = AssetRef(b"", "image/png", crop_frame=(0.25, 0.25, 0.5, 0.5))
            tags[key] = for_output(inherited, crop, "crop", ())[KEY]
        inputs = {
            "mesh": mesh,
            "texture_size": 64,
            "image": png(Image.new("L", (32, 32), 10)),
            "image_2": png(Image.new("L", (32, 32), 220)),
        }
        result = ProjectionMesh(_bake(inputs, tags)[0].data)
        packed = result.image(0, "roughness")
        self.assertEqual(packed.getpixel((32, 32))[1:3], (10, 220))
        self.assertEqual(packed.getpixel((0, 0))[1:3], (204, 0))
        ambiguous = merge(tags.values())
        with self.assertRaisesRegex(ValueError, "multiple projections"):
            _bake(inputs, {"image": ambiguous})
        with self.assertRaisesRegex(ValueError, "does not own"):
            for_output(
                tags["image"], AssetRef(b"", "image/png", node_metadata={PROJECTION: None}), "other", ()
            )


if __name__ == "__main__":
    unittest.main()
