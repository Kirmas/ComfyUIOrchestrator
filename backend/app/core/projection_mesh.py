"""Geometry and material channels of the embedded glTF used by the mesh viewer.

Baking only appends/rebinds material images. Nodes, animation, skinning and
unrelated buffers stay in the source GLB. Coordinates here use glTF's Y-up
model space, also used by model-viewer's public camera API.
"""

import base64
import math
from copy import deepcopy
from dataclasses import dataclass
from io import BytesIO

import numpy as np
from PIL import Image

from app.core.glb_patch import _join, _split, append_texture

CHANNELS = {
    "base_color": "Base Color",
    "metallic": "Metallic",
    "roughness": "Roughness",
    "normal": "Normal",
    "occlusion": "Occlusion",
    "emissive": "Emissive",
}
_SLOTS = {
    "base_color": "baseColorTexture",
    "metallic": "metallicRoughnessTexture",
    "roughness": "metallicRoughnessTexture",
    "normal": "normalTexture",
    "occlusion": "occlusionTexture",
    "emissive": "emissiveTexture",
}
_TYPES = {5120: "i1", 5121: "u1", 5122: "<i2", 5123: "<u2", 5125: "<u4", 5126: "<f4"}
_WIDTH = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}


def png(image):
    out = BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def _matrix(node):
    if "matrix" in node:
        return np.asarray(node["matrix"], dtype=np.float32).reshape(4, 4).T
    x, y, z, w = node.get("rotation", [0, 0, 0, 1])
    mat = np.eye(4, dtype=np.float32)
    mat[:3, :3] = np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ]
    ) * node.get("scale", [1, 1, 1])
    mat[:3, 3] = node.get("translation", [0, 0, 0])
    return mat


@dataclass
class Surface:
    positions: np.ndarray
    indices: np.ndarray
    attributes: dict
    material: int
    first_face: int


class ProjectionMesh:
    def __init__(self, data):
        self.doc, self.binary = _split(data)
        self.arrays = {}
        self.surfaces = []
        self.face_count = 0
        nodes = self.doc.get("nodes", [])
        # A compressed stream needs decoding before its accessors can be read.
        required = set(self.doc.get("extensionsRequired", []))
        unsupported = required & {
            "KHR_draco_mesh_compression",
            "EXT_meshopt_compression",
            "KHR_meshopt_compression",
            "EXT_mesh_gpu_instancing",
        }
        if unsupported:
            raise ValueError("Projection needs a decoded GLB: " + ", ".join(sorted(unsupported)))
        scenes = self.doc.get("scenes", [])
        roots = (
            scenes[self.doc.get("scene", 0)].get("nodes", [])
            if scenes
            else [i for i in range(len(nodes)) if not any(i in n.get("children", []) for n in nodes)]
        )
        worlds = {}

        def visit(i, parent):
            if i in worlds:
                raise ValueError("Invalid cyclic or repeated glTF scene node")
            worlds[i] = parent @ _matrix(nodes[i])
            for child in nodes[i].get("children", []):
                visit(child, worlds[i])

        for i in roots:
            visit(i, np.eye(4, dtype=np.float32))
        for i, world in worlds.items():
            node = nodes[i]
            if "mesh" not in node:
                continue
            mesh = self.doc["meshes"][node["mesh"]]
            for prim in mesh["primitives"]:
                mode = prim.get("mode", 4)
                if mode not in (4, 5, 6):
                    continue
                attrs = prim["attributes"]
                p = self.accessor(attrs["POSITION"]).astype("f4", copy=True)
                for weight, target in zip(
                    node.get("weights", mesh.get("weights", [])), prim.get("targets", [])
                ):
                    if weight and "POSITION" in target:
                        p += weight * self.accessor(target["POSITION"])
                idx = (
                    self.accessor(prim["indices"]).ravel() if "indices" in prim else np.arange(len(p))
                ).astype("u4")
                if mode == 5:
                    idx = np.stack((idx[:-2], idx[1:-1], idx[2:]), axis=1)
                    idx[1::2, :2] = idx[1::2, 1::-1]
                elif mode == 6:
                    idx = np.stack((np.full_like(idx[2:], idx[0]), idx[1:-1], idx[2:]), axis=1)
                idx = np.ascontiguousarray(idx.reshape(-1, 3))
                if np.linalg.det(world[:3, :3]) < 0:
                    idx = idx[:, [0, 2, 1]].copy(order="C")
                if not idx.size:
                    continue
                if idx.max() >= len(p):
                    raise ValueError("Triangle index outside the vertex buffer")
                positions = p @ world[:3, :3].T + world[:3, 3]
                if "skin" in node and "JOINTS_0" in attrs:
                    skin = self.doc["skins"][node["skin"]]
                    inv = (
                        self.accessor(skin["inverseBindMatrices"]).reshape(-1, 4, 4).transpose(0, 2, 1)
                        if "inverseBindMatrices" in skin
                        else [np.eye(4)] * len(skin["joints"])
                    )
                    joint_mats = np.array([worlds[j] @ m for j, m in zip(skin["joints"], inv)], dtype="f4")
                    positions = np.zeros_like(p)
                    # Match the four influences used by the browser's Three.js skinned mesh.
                    joints = self.accessor(attrs["JOINTS_0"])
                    weights = self.accessor(attrs["WEIGHTS_0"]).astype("f4", copy=True)
                    totals = weights.sum(axis=1, keepdims=True)
                    weights /= np.where(totals > 0, totals, 1)
                    weights[totals[:, 0] == 0, 0] = 1
                    for col in range(joints.shape[1]):
                        active = weights[:, col] > 0
                        m = joint_mats[joints[active, col]]
                        positions[active] += (
                            np.einsum("nij,nj->ni", m[:, :3, :3], p[active]) + m[:, :3, 3]
                        ) * weights[active, col, None]
                if "material" not in prim:
                    if not hasattr(self, "_default_material"):
                        materials = self.doc.setdefault("materials", [])
                        self._default_material = len(materials)
                        materials.append({})
                    prim["material"] = self._default_material
                self.surfaces.append(
                    Surface(
                        np.ascontiguousarray(positions, dtype="f4"),
                        idx,
                        attrs,
                        prim["material"],
                        self.face_count + 1,
                    )
                )
                self.face_count += len(idx)
        if not self.surfaces:
            raise ValueError("The mesh has no triangle surfaces")
        self.minimum = np.min([s.positions.min(axis=0) for s in self.surfaces], axis=0)
        self.maximum = np.max([s.positions.max(axis=0) for s in self.surfaces], axis=0)

    def _array(self, view_id, offset, count, width, dtype):
        view = self.doc["bufferViews"][view_id]
        if view.get("buffer", 0) != 0:
            raise ValueError("Embed the GLB's external buffers before projection")
        dtype = np.dtype(dtype)
        stride = view.get("byteStride", dtype.itemsize * width)
        end = offset + max(0, count - 1) * stride + dtype.itemsize * width
        if offset < 0 or end > view["byteLength"]:
            raise ValueError("Accessor exceeds its buffer view")
        return np.ndarray(
            (count, width),
            dtype,
            self.binary,
            offset=view.get("byteOffset", 0) + offset,
            strides=(stride, dtype.itemsize),
        ).copy()

    def accessor(self, i):
        if i not in self.arrays:
            a = self.doc["accessors"][i]
            count, width, dtype = a["count"], _WIDTH[a["type"]], _TYPES[a["componentType"]]
            arr = (
                self._array(a["bufferView"], a.get("byteOffset", 0), count, width, dtype)
                if "bufferView" in a
                else np.zeros((count, width), dtype=dtype)
            )
            if sparse := a.get("sparse"):
                ids, vals = sparse["indices"], sparse["values"]
                index = self._array(
                    ids["bufferView"],
                    ids.get("byteOffset", 0),
                    sparse["count"],
                    1,
                    _TYPES[ids["componentType"]],
                )
                arr[index.ravel()] = self._array(
                    vals["bufferView"], vals.get("byteOffset", 0), sparse["count"], width, dtype
                )
            if a.get("normalized") and arr.dtype.kind in "iu":
                arr = np.maximum(arr.astype("f4") / np.iinfo(arr.dtype).max, -1.0)
            self.arrays[i] = arr
        return self.arrays[i]

    def binding(self, material, channel):
        mat = self.doc["materials"][material]
        holder = (
            mat.setdefault("pbrMetallicRoughness", {})
            if channel in ("base_color", "metallic", "roughness")
            else mat
        )
        return holder, holder.get(_SLOTS[channel], {})

    def uv(self, surface, channel):
        _, binding = self.binding(surface.material, channel)
        tf = binding.get("extensions", {}).get("KHR_texture_transform", {})
        slot = tf.get("texCoord", binding.get("texCoord", 0))
        key = f"TEXCOORD_{slot}"
        if key not in surface.attributes:
            return None
        uv = self.accessor(surface.attributes[key]).astype("f4", copy=False)
        if tf:
            angle = tf.get("rotation", 0)
            c, s = math.cos(angle), math.sin(angle)
            uv = (uv * tf.get("scale", [1, 1])) @ np.array([[c, s], [-s, c]]) + tf.get("offset", [0, 0])
        return np.ascontiguousarray(uv, dtype="f4")

    def image(self, material, channel):
        holder, binding = self.binding(material, channel)
        if "index" in binding:
            texture = self.doc["textures"][binding["index"]]
            source = texture.get(
                "source", texture.get("extensions", {}).get("EXT_texture_webp", {}).get("source")
            )
            if source is None:
                raise ValueError("The material needs a PNG, JPEG or WebP texture for projection")
            spec = self.doc["images"][source]
            if "bufferView" in spec:
                view = self.doc["bufferViews"][spec["bufferView"]]
                start = view.get("byteOffset", 0)
                raw = self.binary[start : start + view["byteLength"]]
            elif spec.get("uri", "").startswith("data:"):
                raw = base64.b64decode(spec["uri"].split(",", 1)[1])
            else:
                raise ValueError("Embed external textures in the mesh before projection")
            image = Image.open(BytesIO(raw)).convert("RGBA")
        else:
            image = Image.new(
                "RGBA", (1, 1), (128, 128, 255, 255) if channel == "normal" else (255, 255, 255, 255)
            )
        planes = list(image.split())
        if channel in ("base_color", "emissive"):
            factors = (
                holder.get("baseColorFactor", [1] * 4)
                if channel == "base_color"
                else holder.get("emissiveFactor", [0] * 3)
            )
            for j, factor in enumerate(factors):
                if factor == 1:
                    continue
                values = np.arange(256) / 255
                if j < 3:
                    linear = (
                        np.where(values <= 0.04045, values / 12.92, ((values + 0.055) / 1.055) ** 2.4)
                        * factor
                    )
                    values = np.where(
                        linear <= 0.0031308, linear * 12.92, 1.055 * linear ** (1 / 2.4) - 0.055
                    )
                else:
                    values = values * factor
                planes[j] = planes[j].point(np.rint(np.clip(values, 0, 1) * 255).astype(int).tolist())
        elif channel in ("metallic", "roughness"):
            for j, key in [(1, "roughnessFactor"), (2, "metallicFactor")]:
                f = holder.get(key, 1)
                if f != 1:
                    planes[j] = planes[j].point([round(v * f) for v in range(256)])
        return Image.merge("RGBA", planes)

    def write_image(self, material, channel, image):
        holder, binding = self.binding(material, channel)
        info = deepcopy(binding)
        old = self.doc["textures"][binding["index"]] if "index" in binding else {}
        info["index"] = append_texture(
            self.doc, self.binary, png(image), CHANNELS[channel], old.get("sampler")
        )
        holder[_SLOTS[channel]] = info
        if channel == "base_color":
            holder["baseColorFactor"] = [1] * 4
        elif channel in ("metallic", "roughness"):
            holder.update(roughnessFactor=1, metallicFactor=1)
        elif channel == "emissive":
            holder["emissiveFactor"] = [1] * 3

    def export(self):
        self.doc["buffers"][0]["byteLength"] = len(self.binary)
        return _join(self.doc, self.binary)
