#!/usr/bin/env python
"""Unit and live-GLB verification for backend/app/core/glb_dedup.py."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from app.core import glb_stats  # noqa: E402
from app.core.glb_dedup import _join_glb, _split_glb, deduplicate_glb_vertices  # noqa: E402


def _make_glb(doc: dict, binary: bytes) -> bytes:
    doc = dict(doc)
    doc["buffers"] = [{"byteLength": len(binary)}]
    return _join_glb(doc, binary)


def _corner_stream(glb_bytes: bytes, prim_idx: int = 0) -> dict[str, bytes]:
    """Expand a primitive's triangle corners in draw order to raw attribute bytes."""
    parsed = _split_glb(glb_bytes)
    assert parsed is not None
    doc, binary = parsed
    prim = doc["meshes"][0]["primitives"][prim_idx]
    accessors = doc["accessors"]
    bvs = doc["bufferViews"]

    n_verts = accessors[prim["attributes"]["POSITION"]]["count"]
    if "indices" in prim:
        i_acc = accessors[prim["indices"]]
        i_bv = bvs[i_acc["bufferView"]]
        i_off = i_bv.get("byteOffset", 0) + i_acc.get("byteOffset", 0)
        dt = {5121: "<u1", 5123: "<u2", 5125: "<u4"}[i_acc["componentType"]]
        indices = np.frombuffer(binary, dtype=dt, count=i_acc["count"], offset=i_off)
    else:
        indices = np.arange(n_verts, dtype=np.uint32)

    out: dict[str, bytes] = {}
    for name, acc_idx in prim["attributes"].items():
        acc = accessors[acc_idx]
        bv = bvs[acc["bufferView"]]
        comp_sz = {5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4}[acc["componentType"]]
        ncomp = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}[acc["type"]]
        elem_sz = comp_sz * ncomp
        off = bv.get("byteOffset", 0) + acc.get("byteOffset", 0)
        stride = bv.get("byteStride") or elem_sz
        raw = np.frombuffer(binary, dtype=np.uint8)
        rows = np.ascontiguousarray(
            np.lib.stride_tricks.as_strided(raw[off:], shape=(acc["count"], elem_sz), strides=(stride, 1))
        )
        out[name] = np.ascontiguousarray(rows[indices]).tobytes()
    return out


def test_unwelded_quad() -> None:
    # Two triangles sharing diagonal (0,0,0)-(1,1,0) -> 6 corners -> 4 vertices.
    pos = np.array(
        [
            [0, 0, 0], [1, 0, 0], [1, 1, 0],
            [0, 0, 0], [1, 1, 0], [0, 1, 0],
        ],
        dtype="<f4",
    ).tobytes()
    idx = np.array([0, 1, 2, 3, 4, 5], dtype="<u2").tobytes()
    glb = _make_glb(
        {
            "asset": {"version": "2.0"},
            "bufferViews": [
                {"buffer": 0, "byteOffset": 0, "byteLength": len(pos)},
                {"buffer": 0, "byteOffset": len(pos), "byteLength": len(idx)},
            ],
            "accessors": [
                {"bufferView": 0, "componentType": 5126, "count": 6, "type": "VEC3"},
                {"bufferView": 1, "componentType": 5123, "count": 6, "type": "SCALAR"},
            ],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
        },
        pos + idx,
    )
    out, info = deduplicate_glb_vertices(glb)
    assert info["changed"] is True
    assert (info["vertices_before"], info["vertices_after"]) == (6, 4)
    assert glb_stats.counts_from_bytes(out) == (4, 2)
    assert _corner_stream(out) == _corner_stream(glb)
    out2, info2 = deduplicate_glb_vertices(out)
    assert info2["changed"] is False
    assert out2 == out
    print("PASS test_unwelded_quad")


def test_hard_edge_preserved() -> None:
    # Shared diagonal has identical positions, but different normals per triangle -> all 6 stay distinct.
    pos = np.array(
        [
            [0, 0, 0], [1, 0, 0], [1, 1, 0],
            [0, 0, 0], [1, 1, 0], [0, 1, 0],
        ],
        dtype="<f4",
    ).tobytes()
    nrm = np.array(
        [
            [0, 0, 1], [0, 0, 1], [0, 0, 1],
            [0, 1, 0], [0, 1, 0], [0, 1, 0],
        ],
        dtype="<f4",
    ).tobytes()
    glb = _make_glb(
        {
            "asset": {"version": "2.0"},
            "bufferViews": [
                {"buffer": 0, "byteOffset": 0, "byteLength": len(pos)},
                {"buffer": 0, "byteOffset": len(pos), "byteLength": len(nrm)},
            ],
            "accessors": [
                {"bufferView": 0, "componentType": 5126, "count": 6, "type": "VEC3"},
                {"bufferView": 1, "componentType": 5126, "count": 6, "type": "VEC3"},
            ],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "NORMAL": 1}}]}],
        },
        pos + nrm,
    )
    out, info = deduplicate_glb_vertices(glb)
    assert info["changed"] is False
    assert out == glb
    print("PASS test_hard_edge_preserved")


def test_unindexed_and_interleaved() -> None:
    # Interleaved [POS(12B), UV(8B)], stride=20, no indices.
    verts = np.array(
        [
            (0.0, 0.0, 0.0, 0.0, 0.0),
            (1.0, 0.0, 0.0, 1.0, 0.0),
            (1.0, 1.0, 0.0, 1.0, 1.0),
            (0.0, 0.0, 0.0, 0.0, 0.0),
            (1.0, 1.0, 0.0, 1.0, 1.0),
            (0.0, 1.0, 0.0, 0.0, 1.0),
        ],
        dtype=[("px", "<f4"), ("py", "<f4"), ("pz", "<f4"), ("u", "<f4"), ("v", "<f4")],
    )
    raw = verts.tobytes()
    glb = _make_glb(
        {
            "asset": {"version": "2.0"},
            "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(raw), "byteStride": 20}],
            "accessors": [
                {"bufferView": 0, "byteOffset": 0, "componentType": 5126, "count": 6, "type": "VEC3"},
                {"bufferView": 0, "byteOffset": 12, "componentType": 5126, "count": 6, "type": "VEC2"},
            ],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 1}}]}],
        },
        raw,
    )
    out, info = deduplicate_glb_vertices(glb)
    assert info["changed"] is True
    assert (info["vertices_before"], info["vertices_after"]) == (6, 4)
    assert glb_stats.counts_from_bytes(out) == (4, 2)
    assert _corner_stream(out) == _corner_stream(glb)
    print("PASS test_unindexed_and_interleaved")


def test_skips_lines_and_morph_targets() -> None:
    pos = np.array([[0, 0, 0], [1, 0, 0], [0, 0, 0], [1, 0, 0]], dtype="<f4").tobytes()
    lines_glb = _make_glb(
        {
            "asset": {"version": "2.0"},
            "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos)}],
            "accessors": [{"bufferView": 0, "componentType": 5126, "count": 4, "type": "VEC3"}],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "mode": 1}]}],
        },
        pos,
    )
    out, info = deduplicate_glb_vertices(lines_glb)
    assert info["changed"] is False and out == lines_glb

    morph_glb = _make_glb(
        {
            "asset": {"version": "2.0"},
            "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos)}],
            "accessors": [
                {"bufferView": 0, "componentType": 5126, "count": 4, "type": "VEC3"},
                {"bufferView": 0, "componentType": 5126, "count": 4, "type": "VEC3"},
            ],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "targets": [{"POSITION": 1}]}]}],
        },
        pos,
    )
    out_m, info_m = deduplicate_glb_vertices(morph_glb)
    assert info_m["vertices_before"] == 4 and info_m["vertices_after"] == 4
    assert glb_stats.counts_from_bytes(out_m)[0] == 4
    print("PASS test_skips_lines_and_morph_targets")


def _read_vec3_accessor(glb_bytes: bytes, acc_idx: int) -> np.ndarray:
    parsed = _split_glb(glb_bytes)
    assert parsed is not None
    doc, binary = parsed
    acc = doc["accessors"][acc_idx]
    bvs = doc["bufferViews"]
    n = acc["count"]
    if "bufferView" in acc:
        bv = bvs[acc["bufferView"]]
        off = bv.get("byteOffset", 0) + acc.get("byteOffset", 0)
        out = np.frombuffer(binary, dtype="<f4", count=n * 3, offset=off).reshape(n, 3).copy()
    else:
        out = np.zeros((n, 3), dtype="<f4")
    if "sparse" in acc:
        sp = acc["sparse"]
        cnt = sp["count"]
        ibv = bvs[sp["indices"]["bufferView"]]
        ioff = ibv.get("byteOffset", 0) + sp["indices"].get("byteOffset", 0)
        idt = {5121: "<u1", 5123: "<u2", 5125: "<u4"}[sp["indices"]["componentType"]]
        idx = np.frombuffer(binary, dtype=idt, count=cnt, offset=ioff)
        vbv = bvs[sp["values"]["bufferView"]]
        voff = vbv.get("byteOffset", 0) + sp["values"].get("byteOffset", 0)
        vals = np.frombuffer(binary, dtype="<f4", count=cnt * 3, offset=voff).reshape(cnt, 3)
        out[idx] = vals
    return out


def test_sparse_morph_packing() -> None:
    n = 100
    pos = np.zeros((n, 3), dtype="<f4")
    pos[0] = [0.0, 0.0, 0.0]
    pos[1] = [1.0, 0.0, 0.0]
    pos[2] = [0.0, 1.0, 0.0]
    idx = np.array([0, 1, 2], dtype="<u2")
    t_sparse = np.zeros((n, 3), dtype="<f4")
    t_sparse[2] = [0.0, 0.25, 0.0]
    t_zero = np.zeros((n, 3), dtype="<f4")

    p_b, i_b, ts_b, tz_b = pos.tobytes(), idx.tobytes(), t_sparse.tobytes(), t_zero.tobytes()
    glb = _make_glb(
        {
            "asset": {"version": "2.0"},
            "bufferViews": [
                {"buffer": 0, "byteOffset": 0, "byteLength": len(p_b)},
                {"buffer": 0, "byteOffset": len(p_b), "byteLength": len(i_b)},
                {"buffer": 0, "byteOffset": len(p_b) + len(i_b), "byteLength": len(ts_b)},
                {"buffer": 0, "byteOffset": len(p_b) + len(i_b) + len(ts_b), "byteLength": len(tz_b)},
            ],
            "accessors": [
                {"bufferView": 0, "componentType": 5126, "count": n, "type": "VEC3"},
                {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
                {"bufferView": 2, "componentType": 5126, "count": n, "type": "VEC3"},
                {"bufferView": 3, "componentType": 5126, "count": n, "type": "VEC3"},
            ],
            "meshes": [
                {
                    "name": "MorphTest",
                    "extras": {"targetNames": ["Lift", "Empty"]},
                    "primitives": [
                        {"attributes": {"POSITION": 0}, "indices": 1, "targets": [{"POSITION": 2}, {"POSITION": 3}]}
                    ],
                }
            ],
            "nodes": [{"mesh": 0}],
            "scenes": [{"nodes": [0]}],
            "scene": 0,
        },
        p_b + i_b + ts_b + tz_b,
    )
    out, info = deduplicate_glb_vertices(glb)
    assert info["changed"] is True
    assert info["morph_accessors_sparsified"] == 1
    assert info["morph_accessors_zeroed"] == 1
    assert np.array_equal(_read_vec3_accessor(out, 2), t_sparse)
    assert np.array_equal(_read_vec3_accessor(out, 3), t_zero)

    out2, info2 = deduplicate_glb_vertices(out)
    assert info2["changed"] is False and out2 == out

    if os.path.isfile("/opt/blender/blender"):
        with tempfile.NamedTemporaryFile(suffix=".glb", delete=False) as f:
            f.write(out)
            path = f.name
        try:
            script = (
                "import bpy\n"
                "bpy.ops.wm.read_factory_settings(use_empty=True)\n"
                f"bpy.ops.import_scene.gltf(filepath={path!r})\n"
                "obj = [o for o in bpy.context.scene.objects if o.type == 'MESH'][0]\n"
                "sk = obj.data.shape_keys\n"
                "print('SK:', [(kb.name, round(kb.data[2].co.z, 3)) for kb in sk.key_blocks])\n"
            )
            res = subprocess.run(
                ["/opt/blender/blender", "--background", "--python-expr", script],
                capture_output=True,
                text=True,
                check=True,
            )
            assert "SK: [('Basis', 1.0), ('Lift', 1.25), ('Empty', 1.0)]" in res.stdout, res.stdout
        finally:
            os.unlink(path)
    print("PASS test_sparse_morph_packing")


def test_live_glbs() -> None:
    url = os.environ.get("ORCH_API_URL")
    tok = os.environ.get("ORCH_API_TOKEN")
    if not url or not tok:
        print("SKIP test_live_glbs (ORCH_API_URL/ORCH_API_TOKEN not set)")
        return

    def fetch(asset_id: str) -> bytes:
        req = urllib.request.Request(f"{url}/api/assets/{asset_id}/file", headers={"Authorization": f"Bearer {tok}"})
        return urllib.request.urlopen(req).read()

    loincloth = fetch("24d1c93c-515d-46af-9982-24e1430472db")
    out, info = deduplicate_glb_vertices(loincloth)
    assert info["changed"] is False, info
    assert glb_stats.counts_from_bytes(out) == (4499, 7389)
    print(f"PASS test_live_loincloth_already_deduped: 4499 verts, {len(out)} bytes")

    face = fetch("2df326b6-dc60-44e3-8402-93acf881a444")
    out_f, info_f = deduplicate_glb_vertices(face)
    assert info_f["changed"] is True, info_f
    assert len(out_f) < 210_000_000, len(out_f)
    assert glb_stats.counts_from_bytes(out_f) == (34657, 64094)

    doc_in, _ = _split_glb(face)
    doc_out, _ = _split_glb(out_f)
    for pi in (0, 3):
        p_in = doc_in["meshes"][0]["primitives"][pi]
        p_out = doc_out["meshes"][0]["primitives"][pi]
        for ti in (0, 615, 618, 857):
            for attr in ("POSITION", "NORMAL"):
                a_in = _read_vec3_accessor(face, p_in["targets"][ti][attr])
                a_out = _read_vec3_accessor(out_f, p_out["targets"][ti][attr])
                assert np.array_equal(a_in, a_out), (pi, ti, attr)

    out_f2, info_f2 = deduplicate_glb_vertices(out_f)
    assert info_f2["changed"] is False and out_f2 == out_f
    print(f"PASS test_live_eshetiel_sparse_morphs: {len(face)/1e6:.1f}MB -> {len(out_f)/1e6:.1f}MB")


if __name__ == "__main__":
    test_unwelded_quad()
    test_hard_edge_preserved()
    test_unindexed_and_interleaved()
    test_skips_lines_and_morph_targets()
    test_sparse_morph_packing()
    test_live_glbs()
    print("ALL TESTS PASSED")
