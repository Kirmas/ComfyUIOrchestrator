#!/usr/bin/env python3
"""mesh_simplify._accessor on EXT_meshopt_compression views (16/32-bit indices).

    backend/.venv/bin/python scripts/glb_meshopt_test.py
"""
import sys
from pathlib import Path

import numpy as np
from meshoptimizer import encoder

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from app.core.mesh_simplify import _accessor  # noqa: E402

side = 50
u, v = np.meshgrid(np.arange(side, dtype=np.float32), np.arange(side, dtype=np.float32))
points = np.ascontiguousarray(np.stack([u, v, u * v / side], axis=-1).reshape(-1, 3))
a = (np.arange(side - 1)[None, :] + side * np.arange(side - 1)[:, None]).reshape(-1)
faces = np.stack([a, a + 1, a + side, a + 1, a + side + 1, a + side], axis=1).reshape(-1).astype(np.uint32)


def rotations(tri: np.ndarray) -> np.ndarray:
    """Triangles rotated to start at their smallest index (the codec may rotate them)."""
    tri = tri.reshape(-1, 3).astype(np.int64)
    first = tri.argmin(axis=1)[:, None]
    return np.take_along_axis(tri, (first + np.arange(3)) % 3, axis=1)


for index_type, component in ((np.uint16, 5123), (np.uint32, 5125)):
    pos = bytes(encoder.encode_vertex_buffer(points, len(points), 12))
    idx = bytes(encoder.encode_index_buffer(faces, len(faces), len(points)))
    size = np.dtype(index_type).itemsize

    def view(offset, length, stride, count, mode):
        ext = {"buffer": 0, "byteOffset": offset, "byteLength": length, "byteStride": stride,
               "count": count, "mode": mode}
        return {"buffer": 1, "byteLength": count * stride, "extensions": {"EXT_meshopt_compression": ext}}

    doc = {
        "bufferViews": [view(0, len(pos), 12, len(points), "ATTRIBUTES"),
                        view(len(pos), len(idx), size, len(faces), "TRIANGLES")],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": len(points), "type": "VEC3"},
                      {"bufferView": 1, "componentType": component, "count": len(faces), "type": "SCALAR"}],
    }
    blob = memoryview(pos + idx)
    assert np.array_equal(_accessor(doc, blob, 0), points), "positions differ"
    assert np.array_equal(rotations(_accessor(doc, blob, 1)), rotations(faces)), f"{size * 8}-bit indices differ"
    print(f"ok: {size * 8}-bit indices")
