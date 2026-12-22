"""Unpacking `EXT_meshopt_compression` buffer views of a GLB.

Tripo (through gltfpack) delivers its meshes this way: the accessors point at a
"fallback" buffer that isn't in the file, and the real bytes are a compressed
stream in the BIN chunk. The browser viewer and Blender decode it themselves;
this is for our own numpy readers (mesh_simplify._accessor).
"""

import numpy as np

EXTENSION = "EXT_meshopt_compression"


def decode_buffer_view(ext: dict, blob: memoryview) -> np.ndarray:
    """The uncompressed bytes (uint8, count * byteStride long) of one view."""
    from meshoptimizer import decoder  # imported late: loads a native library

    count, stride, mode = ext["count"], ext["byteStride"], ext["mode"]
    start = ext.get("byteOffset", 0)
    data = blob[start : start + ext["byteLength"]]
    if ext.get("buffer", 0) != 0 or len(data) != ext["byteLength"]:
        raise ValueError("compressed data lies outside the GLB")
    if mode == "ATTRIBUTES":
        # A void dtype makes the wrapper allocate exactly count * stride bytes.
        out = decoder.decode_vertex_buffer(count, stride, data, dtype=np.dtype((np.void, stride)))
        unfilter = {
            "NONE": None,
            "OCTAHEDRAL": decoder.decode_filter_oct,
            "QUATERNION": decoder.decode_filter_quat,
            "EXPONENTIAL": decoder.decode_filter_exp,
        }[ext.get("filter", "NONE")]
        if unfilter:
            out = unfilter(out, count, stride)
        return out.view(np.uint8)
    decode = {"TRIANGLES": decoder.decode_index_buffer, "INDICES": decoder.decode_index_sequence}[mode]
    # The wrapper's array is always uint32-typed; 16-bit indices fill its first half.
    return decode(count, stride, data).view(np.uint8)[: count * stride]
