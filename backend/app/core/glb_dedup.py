"""Exact byte-for-byte vertex deduplication for binary glTF (.glb) files.

Unreal's glTF exporter in `bExportSourceModel` mode writes raw FMeshDescription
triangle corners without welding shared vertices, inflating vertex counts to
~3 * triangles (5x larger than Unreal/Blender). Merging vertices only when the
raw bytes of *every* vertex attribute (POSITION, NORMAL, TANGENT, TEXCOORD_*,
COLOR_*, JOINTS_*, WEIGHTS_*) match identically preserves hard edges, UV seams,
tangents, skinning weights, and triangle order losslessly.
"""

from __future__ import annotations

import json
import struct
from typing import Any

import numpy as np

_MAGIC = b"glTF"
_JSON_CHUNK = 0x4E4F534A
_BIN_CHUNK = 0x004E4942

_UNSUPPORTED_EXTENSIONS = {
    "KHR_draco_mesh_compression",
    "EXT_meshopt_compression",
}

_COMPONENT_SIZE = {
    5120: 1,  # BYTE
    5121: 1,  # UNSIGNED_BYTE
    5122: 2,  # SHORT
    5123: 2,  # UNSIGNED_SHORT
    5125: 4,  # UNSIGNED_INT
    5126: 4,  # FLOAT
}

_TYPE_COUNT = {
    "SCALAR": 1,
    "VEC2": 2,
    "VEC3": 3,
    "VEC4": 4,
}

_INDEX_DTYPE = {
    5121: np.dtype("<u1"),
    5123: np.dtype("<u2"),
    5125: np.dtype("<u4"),
}


def _pad(b: bytes | bytearray, fill: bytes) -> bytes:
    return bytes(b) + fill * ((4 - len(b) % 4) % 4)


def _split_glb(data: bytes) -> tuple[dict[str, Any], bytes] | None:
    if len(data) < 20:
        return None
    magic, version, total_len = struct.unpack_from("<4sII", data, 0)
    if magic != _MAGIC or version != 2 or total_len > len(data):
        return None
    jlen, jtype = struct.unpack_from("<II", data, 12)
    if jtype != _JSON_CHUNK or 20 + jlen > total_len:
        return None
    try:
        doc = json.loads(data[20 : 20 + jlen])
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(doc, dict):
        return None

    pos = 20 + jlen
    binary = b""
    if pos + 8 <= total_len:
        blen, btype = struct.unpack_from("<II", data, pos)
        if btype == _BIN_CHUNK and pos + 8 + blen <= total_len:
            binary = data[pos + 8 : pos + 8 + blen]
    return doc, binary


def _join_glb(doc: dict[str, Any], binary: bytes | bytearray) -> bytes:
    j = _pad(json.dumps(doc, separators=(",", ":")).encode("utf-8"), b" ")
    b = _pad(binary, b"\0")
    total = 12 + 8 + len(j) + (8 + len(b) if b else 0)
    parts = [struct.pack("<4sII", _MAGIC, 2, total), struct.pack("<II", len(j), _JSON_CHUNK), j]
    if b:
        parts.extend([struct.pack("<II", len(b), _BIN_CHUNK), b])
    return b"".join(parts)


def _count_accessor_refs(doc: dict[str, Any]) -> dict[int, int]:
    counts: dict[int, int] = {}

    def bump(idx: Any) -> None:
        if isinstance(idx, int) and not isinstance(idx, bool):
            counts[idx] = counts.get(idx, 0) + 1

    for mesh in doc.get("meshes", []):
        for prim in mesh.get("primitives", []):
            for idx in prim.get("attributes", {}).values():
                bump(idx)
            bump(prim.get("indices"))
            for target in prim.get("targets", []):
                if isinstance(target, dict):
                    for idx in target.values():
                        bump(idx)
    for skin in doc.get("skins", []):
        bump(skin.get("inverseBindMatrices"))
    for anim in doc.get("animations", []):
        for sampler in anim.get("samplers", []):
            bump(sampler.get("input"))
            bump(sampler.get("output"))
    return counts


def _read_attr_bytes(
    bv_bytes: bytes,
    acc: dict[str, Any],
    bv: dict[str, Any],
    count: int,
) -> np.ndarray | None:
    ct = acc.get("componentType")
    tp = acc.get("type")
    if ct not in _COMPONENT_SIZE or tp not in _TYPE_COUNT:
        return None
    elem_bytes = _COMPONENT_SIZE[ct] * _TYPE_COUNT[tp]
    acc_off = acc.get("byteOffset", 0)
    stride = bv.get("byteStride") or elem_bytes
    if acc_off < 0 or stride < elem_bytes:
        return None
    if acc_off + (count - 1) * stride + elem_bytes > len(bv_bytes):
        return None
    buf = np.frombuffer(bv_bytes, dtype=np.uint8)
    if stride == elem_bytes:
        return buf[acc_off : acc_off + count * elem_bytes].reshape(count, elem_bytes)
    strided = np.lib.stride_tricks.as_strided(
        buf[acc_off:],
        shape=(count, elem_bytes),
        strides=(stride, 1),
    )
    return np.ascontiguousarray(strided)


def _walk_buffer_views(obj: Any, used: set[int] | None = None, remap: dict[int, int] | None = None) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "bufferView" and isinstance(v, int) and not isinstance(v, bool):
                if used is not None:
                    used.add(v)
                if remap is not None and v in remap:
                    obj[k] = remap[v]
            else:
                _walk_buffer_views(v, used, remap)
    elif isinstance(obj, list):
        for item in obj:
            _walk_buffer_views(item, used, remap)


def deduplicate_glb_vertices(data: bytes) -> tuple[bytes, dict[str, Any]]:
    """Merge byte-identical vertex corners in eligible triangle primitives.

    Returns ``(glb_bytes, info)``; if nothing changed, returns ``data`` untouched.
    """
    parsed = _split_glb(data)
    if parsed is None:
        return data, {"changed": False, "vertices_before": 0, "vertices_after": 0, "skipped_reason": "invalid_glb"}

    doc, binary = parsed
    buffers = doc.get("buffers", [])
    if len(buffers) != 1 or "uri" in buffers[0] or not binary:
        return data, {"changed": False, "vertices_before": 0, "vertices_after": 0, "skipped_reason": "unsupported_buffers"}

    exts = set(doc.get("extensionsUsed", [])) | set(doc.get("extensionsRequired", []))
    if exts & _UNSUPPORTED_EXTENSIONS:
        return data, {"changed": False, "vertices_before": 0, "vertices_after": 0, "skipped_reason": "compressed_mesh"}

    accessors: list[dict[str, Any]] = doc.get("accessors", [])
    buffer_views: list[dict[str, Any]] = doc.get("bufferViews", [])
    bv_payloads: list[bytes] = []
    for bv in buffer_views:
        off = bv.get("byteOffset", 0)
        blen = bv.get("byteLength", 0)
        if off < 0 or blen < 0 or off + blen > len(binary):
            return data, {"changed": False, "vertices_before": 0, "vertices_after": 0, "skipped_reason": "bad_buffer_view"}
        bv_payloads.append(binary[off : off + blen])

    acc_refs = _count_accessor_refs(doc)
    vertices_before = 0
    vertices_after = 0
    changed = False

    for mesh in doc.get("meshes", []):
        for prim in mesh.get("primitives", []):
            attrs = prim.get("attributes")
            if not isinstance(attrs, dict) or "POSITION" not in attrs:
                continue
            pos_idx = attrs["POSITION"]
            if not (0 <= pos_idx < len(accessors)):
                continue
            n = int(accessors[pos_idx].get("count", 0))
            vertices_before += n

            # Skip non-triangle modes, morph targets, and empty primitives.
            if prim.get("mode", 4) != 4 or prim.get("targets") or n <= 0:
                vertices_after += n
                continue

            # Validate every vertex attribute accessor and read raw byte slices.
            attr_items: list[tuple[int, np.ndarray]] = []
            eligible = True
            for acc_idx in attrs.values():
                if not isinstance(acc_idx, int) or not (0 <= acc_idx < len(accessors)):
                    eligible = False
                    break
                acc = accessors[acc_idx]
                if (
                    acc_refs.get(acc_idx, 0) != 1
                    or "bufferView" not in acc
                    or "sparse" in acc
                    or "extensions" in acc
                    or int(acc.get("count", -1)) != n
                ):
                    eligible = False
                    break
                bv_idx = acc["bufferView"]
                if not (0 <= bv_idx < len(buffer_views)) or "extensions" in buffer_views[bv_idx]:
                    eligible = False
                    break
                arr = _read_attr_bytes(bv_payloads[bv_idx], acc, buffer_views[bv_idx], n)
                if arr is None:
                    eligible = False
                    break
                attr_items.append((acc_idx, arr))

            if not eligible or not attr_items:
                vertices_after += n
                continue

            # Validate existing index accessor if present.
            old_idx_arr: np.ndarray | None = None
            has_indices = "indices" in prim
            if has_indices:
                i_idx = prim["indices"]
                if not isinstance(i_idx, int) or not (0 <= i_idx < len(accessors)):
                    vertices_after += n
                    continue
                i_acc = accessors[i_idx]
                i_ct = i_acc.get("componentType")
                if (
                    acc_refs.get(i_idx, 0) != 1
                    or "bufferView" not in i_acc
                    or "sparse" in i_acc
                    or "extensions" in i_acc
                    or i_ct not in _INDEX_DTYPE
                    or i_acc.get("type") != "SCALAR"
                ):
                    vertices_after += n
                    continue
                i_bv_idx = i_acc["bufferView"]
                if not (0 <= i_bv_idx < len(buffer_views)) or "extensions" in buffer_views[i_bv_idx]:
                    vertices_after += n
                    continue
                i_bv = buffer_views[i_bv_idx]
                i_dtype = _INDEX_DTYPE[i_ct]
                i_stride = i_bv.get("byteStride")
                if i_stride is not None and i_stride != i_dtype.itemsize:
                    vertices_after += n
                    continue
                i_off = i_acc.get("byteOffset", 0)
                i_count = int(i_acc.get("count", 0))
                i_bytes = bv_payloads[i_bv_idx]
                if i_off < 0 or i_off + i_count * i_dtype.itemsize > len(i_bytes):
                    vertices_after += n
                    continue
                old_idx_arr = np.frombuffer(i_bytes, dtype=i_dtype, count=i_count, offset=i_off)
                if old_idx_arr.size > 0 and int(old_idx_arr.max()) >= n:
                    vertices_after += n
                    continue

            # Pack all attribute bytes per vertex row and deduplicate identically.
            packed = np.ascontiguousarray(np.concatenate([arr for _, arr in attr_items], axis=1))
            row_view = packed.view(np.dtype((np.void, packed.shape[1]))).ravel()
            _, first_idx, inverse = np.unique(row_view, return_index=True, return_inverse=True)
            new_n = int(len(first_idx))
            if new_n >= n:
                vertices_after += n
                continue

            # Preserve first-appearance vertex ordering.
            order = np.argsort(first_idx)
            keep = first_idx[order]
            remap = np.empty(new_n, dtype=np.uint32)
            remap[order] = np.arange(new_n, dtype=np.uint32)
            new_vert_of_old = remap[inverse.ravel()]

            new_idx = new_vert_of_old[old_idx_arr] if old_idx_arr is not None else new_vert_of_old
            if new_n < 65535:
                out_ct = 5123  # UNSIGNED_SHORT (max 65534, 65535 reserved for primitive restart)
                out_idx_bytes = np.ascontiguousarray(new_idx.astype("<u2")).tobytes()
            else:
                out_ct = 5125  # UNSIGNED_INT
                out_idx_bytes = np.ascontiguousarray(new_idx.astype("<u4")).tobytes()

            for acc_idx, arr in attr_items:
                new_bytes = np.ascontiguousarray(arr[keep]).tobytes()
                new_bv_idx = len(buffer_views)
                buffer_views.append({"buffer": 0, "byteOffset": 0, "byteLength": len(new_bytes), "target": 34962})
                bv_payloads.append(new_bytes)
                acc = accessors[acc_idx]
                acc["bufferView"] = new_bv_idx
                acc["count"] = new_n
                acc.pop("byteOffset", None)

            idx_bv_idx = len(buffer_views)
            buffer_views.append({"buffer": 0, "byteOffset": 0, "byteLength": len(out_idx_bytes), "target": 34963})
            bv_payloads.append(out_idx_bytes)
            if has_indices:
                i_acc = accessors[prim["indices"]]
                i_acc["bufferView"] = idx_bv_idx
                i_acc["componentType"] = out_ct
                i_acc["count"] = int(len(new_idx))
                i_acc["type"] = "SCALAR"
                i_acc.pop("byteOffset", None)
                i_acc.pop("min", None)
                i_acc.pop("max", None)
                i_acc.pop("normalized", None)
            else:
                accessors.append(
                    {
                        "bufferView": idx_bv_idx,
                        "componentType": out_ct,
                        "count": int(len(new_idx)),
                        "type": "SCALAR",
                    }
                )
                prim["indices"] = len(accessors) - 1

            vertices_after += new_n
            changed = True

    # Losslessly pack zero-heavy morph target accessors into standard glTF 2.0
    # sparse accessors (and drop bufferViews on all-zero targets).
    morph_accessors_sparsified = 0
    morph_accessors_zeroed = 0
    for mesh in doc.get("meshes", []):
        for prim in mesh.get("primitives", []):
            for target in prim.get("targets", []):
                if not isinstance(target, dict):
                    continue
                for acc_idx in target.values():
                    if not isinstance(acc_idx, int) or not (0 <= acc_idx < len(accessors)):
                        continue
                    acc = accessors[acc_idx]
                    if (
                        acc_refs.get(acc_idx, 0) != 1
                        or "bufferView" not in acc
                        or "sparse" in acc
                        or "extensions" in acc
                        or acc.get("componentType") != 5126
                        or acc.get("type") != "VEC3"
                    ):
                        continue
                    n = int(acc.get("count", 0))
                    if n <= 0:
                        continue
                    bv_idx = acc["bufferView"]
                    if not (0 <= bv_idx < len(buffer_views)):
                        continue
                    bv = buffer_views[bv_idx]
                    if "extensions" in bv or bv.get("byteStride") not in (None, 12):
                        continue
                    acc_off = acc.get("byteOffset", 0)
                    bv_bytes = bv_payloads[bv_idx]
                    if acc_off < 0 or acc_off + n * 12 > len(bv_bytes):
                        continue

                    arr = np.frombuffer(bv_bytes, dtype="<f4", count=n * 3, offset=acc_off).reshape(n, 3)
                    nz_idx = np.flatnonzero(np.any(arr != 0.0, axis=1))
                    if nz_idx.size == 0:
                        acc.pop("bufferView", None)
                        acc.pop("byteOffset", None)
                        morph_accessors_zeroed += 1
                        changed = True
                        continue

                    idx_ct = 5123 if n < 65536 else 5125
                    idx_itemsize = 2 if idx_ct == 5123 else 4
                    sparse_bytes = int(nz_idx.size) * (idx_itemsize + 12)
                    if sparse_bytes >= n * 12:
                        continue

                    idx_bytes = np.ascontiguousarray(nz_idx.astype("<u2" if idx_ct == 5123 else "<u4")).tobytes()
                    val_bytes = np.ascontiguousarray(arr[nz_idx]).tobytes()
                    # glTF 2.0 forbids "target" on sparse bufferViews.
                    idx_bv_idx = len(buffer_views)
                    buffer_views.append({"buffer": 0, "byteOffset": 0, "byteLength": len(idx_bytes)})
                    bv_payloads.append(idx_bytes)
                    val_bv_idx = len(buffer_views)
                    buffer_views.append({"buffer": 0, "byteOffset": 0, "byteLength": len(val_bytes)})
                    bv_payloads.append(val_bytes)

                    acc.pop("bufferView", None)
                    acc.pop("byteOffset", None)
                    acc["sparse"] = {
                        "count": int(nz_idx.size),
                        "indices": {"bufferView": idx_bv_idx, "componentType": idx_ct},
                        "values": {"bufferView": val_bv_idx},
                    }
                    morph_accessors_sparsified += 1
                    changed = True

    if not changed:
        return data, {
            "changed": False,
            "vertices_before": vertices_before,
            "vertices_after": vertices_after,
            "morph_accessors_sparsified": 0,
            "morph_accessors_zeroed": 0,
        }

    # Drop orphaned bufferViews and pack the binary chunk cleanly with 4-byte alignment.
    used_bvs: set[int] = set()
    _walk_buffer_views(doc, used=used_bvs)
    compact_bvs: list[dict[str, Any]] = []
    old_to_new: dict[int, int] = {}
    new_bin = bytearray()
    for old_idx in sorted(used_bvs):
        new_bin.extend(b"\0" * (-len(new_bin) % 4))
        bv = dict(buffer_views[old_idx])
        raw = bv_payloads[old_idx]
        bv["byteOffset"] = len(new_bin)
        bv["byteLength"] = len(raw)
        new_bin.extend(raw)
        old_to_new[old_idx] = len(compact_bvs)
        compact_bvs.append(bv)

    _walk_buffer_views(doc, remap=old_to_new)
    doc["bufferViews"] = compact_bvs
    doc["buffers"][0]["byteLength"] = len(new_bin)

    out_bytes = _join_glb(doc, new_bin)
    return out_bytes, {
        "changed": True,
        "vertices_before": vertices_before,
        "vertices_after": vertices_after,
        "morph_accessors_sparsified": morph_accessors_sparsified,
        "morph_accessors_zeroed": morph_accessors_zeroed,
        "bytes_before": len(data),
        "bytes_after": len(out_bytes),
    }
