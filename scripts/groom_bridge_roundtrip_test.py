"""Round-trip tests for GroomLab `.groom` and Unreal `UGRM` groom bridge pipelines.

Run with backend venv Python:
    backend/.venv/bin/python scripts/groom_bridge_roundtrip_test.py
"""
import asyncio
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
PYALEMBIC = BACKEND / "app" / "blender_addons" / "GroomExporter" / "PyAlembic"
BLENDER = "/opt/blender/blender"

sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(PYALEMBIC))

from app.core.abc_convert import ABC_MIME, abc_to_glb
from app.core.groom_convert import GROOM_MIME, groom_to_glb, groom_to_ue_abc, is_groom
from app.core.ue_groom_abc import (
    FLAG_AO,
    FLAG_CLOSEST_GUIDES,
    FLAG_COLORS,
    FLAG_GUIDES,
    FLAG_GUIDE_WEIGHTS,
    FLAG_ROOT_UVS,
    FLAG_ROUGHNESS,
    FLAG_STRAND_IDS,
    FLAG_WIDTHS,
    is_ue_groom_binary,
    ue_groom_to_abc,
)
from app.core.upload_type import resolve_upload
from app.db.models import AssetKind


def _extract_glb_attr(glb: bytes, mesh_index: int = 0, attr: str = "POSITION") -> np.ndarray:
    n = struct.unpack("<I", glb[12:16])[0]
    doc = json.loads(glb[20 : 20 + n])
    acc_idx = doc["meshes"][mesh_index]["primitives"][0]["attributes"][attr]
    acc = doc["accessors"][acc_idx]
    bv = doc["bufferViews"][acc["bufferView"]]
    off = 20 + n + 8 + bv.get("byteOffset", 0) + acc.get("byteOffset", 0)
    return np.frombuffer(glb[off : off + acc["count"] * 12], dtype=np.float32).reshape(-1, 3).copy()


def _extract_glb_positions(glb: bytes, mesh_index: int = 0) -> np.ndarray:
    return _extract_glb_attr(glb, mesh_index, "POSITION")


def _extract_glb_extras(glb: bytes, node_index: int = 0) -> dict:
    n = struct.unpack("<I", glb[12:16])[0]
    doc = json.loads(glb[20 : 20 + n])
    return doc["nodes"][node_index].get("extras") or {}


def _build_ugrm_v1() -> tuple[bytes, np.ndarray]:
    """Synthesize a 2-group UGRM v1 binary with known coordinates & all attributes.

    Blender coords (bx, by, bz) in metres -> UE coords (bx*100, -by*100, bz*100) in cm.
    Returns (ugrm_bytes, expected_blender_tips_in_metres).
    """
    # Group 0: 4 strands (2 guides + 2 interpolated), 3 points each
    # Group 1: 2 strands, 3 points each (plus 1 degenerate 1-point strand to test filtering)
    blender_roots_0 = [(0.10, 0.00, 0.0), (0.20, 0.00, 0.0), (0.00, 0.15, 0.0), (0.00, 0.25, 0.0)]
    strands_0 = [[(x, y, 0.1 * j) for j in range(3)] for (x, y, _) in blender_roots_0]

    blender_roots_1 = [(-0.10, 0.05, 0.0), (-0.15, -0.05, 0.0)]
    strands_1 = [[(x, y, 0.12 * j) for j in range(3)] for (x, y, _) in blender_roots_1]
    degenerate_1 = [[(-0.2, 0.0, 0.0)]]  # 1-point strand should be dropped cleanly

    all_tips = np.array([s[-1] for s in strands_0 + strands_1], dtype=np.float32)

    def to_ue_pts(strands):
        pts = np.array([p for s in strands for p in s], dtype=np.float32) * 100.0
        pts[:, 1] *= -1.0
        return pts

    flags = (
        FLAG_WIDTHS
        | FLAG_ROOT_UVS
        | FLAG_GUIDES
        | FLAG_STRAND_IDS
        | FLAG_CLOSEST_GUIDES
        | FLAG_GUIDE_WEIGHTS
        | FLAG_COLORS
        | FLAG_ROUGHNESS
        | FLAG_AO
    )

    out = bytearray()
    out += struct.pack("<4sII", b"UGRM", 1, 2)

    # Group 0
    g0_name = b"Scalp_Main"
    nv0 = np.array([3, 3, 3, 3], dtype="<i4")
    pos0 = to_ue_pts(strands_0).astype("<f4")
    w0 = np.full(12, 0.02, dtype="<f4")
    uv0 = np.array([[0.1, 0.2], [0.3, 0.4], [0.5, 0.6], [0.7, 0.8]], dtype="<f4")
    guide0 = np.array([1, 1, 0, 0], dtype="<i4")
    sid0 = np.array([0, 1, 2, 3], dtype="<i4")
    cg0 = np.array([[0, 1, 0], [0, 1, 0], [0, 1, 0], [1, 0, 0]], dtype="<i4")
    gw0 = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.7, 0.3, 0.0], [0.6, 0.4, 0.0]], dtype="<f4")
    col0 = np.tile(np.array([0.8, 0.3, 0.1], dtype="<f4"), (12, 1))
    rough0 = np.full(12, 0.35, dtype="<f4")
    ao0 = np.full(12, 0.85, dtype="<f4")

    out += struct.pack("<I", len(g0_name)) + g0_name
    out += struct.pack("<iIII", 0, 4, 12, flags)
    for arr in (nv0, pos0, w0, uv0, guide0, sid0, cg0, gw0, col0, rough0, ao0):
        out += arr.tobytes()

    # Group 1 (includes 1-point strand that must be filtered)
    g1_name = b"Bangs_Extra"
    strands_1_all = strands_1 + degenerate_1
    nv1 = np.array([3, 3, 1], dtype="<i4")
    pos1 = to_ue_pts(strands_1_all).astype("<f4")
    w1 = np.full(7, 0.015, dtype="<f4")
    uv1 = np.array([[0.2, 0.2], [0.4, 0.4], [0.9, 0.9]], dtype="<f4")
    guide1 = np.array([1, 0, 0], dtype="<i4")
    sid1 = np.array([0, 1, 2], dtype="<i4")
    cg1 = np.array([[0, 0, 0], [0, 0, 0], [0, 0, 0]], dtype="<i4")
    gw1 = np.array([[1.0, 0.0, 0.0], [1.0, 0.0, 0.0], [1.0, 0.0, 0.0]], dtype="<f4")
    col1 = np.tile(np.array([0.2, 0.5, 0.9], dtype="<f4"), (7, 1))
    rough1 = np.full(7, 0.45, dtype="<f4")
    ao1 = np.full(7, 0.75, dtype="<f4")

    out += struct.pack("<I", len(g1_name)) + g1_name
    out += struct.pack("<iIII", 1, 3, 7, flags)
    for arr in (nv1, pos1, w1, uv1, guide1, sid1, cg1, gw1, col1, rough1, ao1):
        out += arr.tobytes()

    return bytes(out), all_tips


def test_part_a_and_b_groomlab():
    print("--- Part A & B: GroomLab .groom preview, UE .abc export, and Blender bridge import ---")
    tmp = tempfile.mkdtemp(prefix="orch_gl_rt_")
    scripts_dir = Path(tmp) / "scripts" / "addons"
    cfg_dir = Path(tmp) / "config"
    scripts_dir.mkdir(parents=True)
    cfg_dir.mkdir(parents=True)
    os.symlink(BACKEND / "app" / "bridge_plugins" / "blender" / "orchestrator_bridge", scripts_dir / "orchestrator_bridge")

    groom_path = Path(tmp) / "sample.groom"
    two_group_path = Path(tmp) / "two_group.groom"
    no_color_path = Path(tmp) / "no_haircolor.groom"
    blender_script = f"""
import sys
sys.path.insert(0, {str(scripts_dir)!r})
import bpy, addon_utils, os, shutil, tempfile, numpy as np
bpy.ops.preferences.addon_enable(module="bl_ext.system.groomlab")
addon_utils.enable("orchestrator_bridge", default_set=True)
import orchestrator_bridge as ob
from bl_ext.system.groomlab import groom, process

for o in list(bpy.data.objects):
    bpy.data.objects.remove(o)

bpy.ops.mesh.primitive_uv_sphere_add(radius=0.1)
scalp = bpy.context.active_object
groom.create_groom(bpy.context, scalp, preset="hair_basics", guide_count=8, guides="flat")
groom.flush()

# Verify _groomlab_scalps resolves from HAIR or GUIDES, never plain SCALP
hair_obj = scalp.groomlab.hair
assert hair_obj is not None
gl_mod, scalps = ob._groomlab_scalps([hair_obj], hair_obj)
assert gl_mod is not None and scalps == [scalp], (gl_mod, scalps)

guides_obj = scalp.groomlab.guides
if guides_obj is not None:
    assert ob._groomlab_scalps([guides_obj], guides_obj)[1] == [scalp]

# GroomLab sets hide_select=True on hair_obj, so Outliner click sets active_object only
for o in bpy.data.objects:
    o.select_set(False)
bpy.context.view_layer.objects.active = hair_obj
assert ob._target_objects(bpy.context) == [hair_obj], ob._target_objects(bpy.context)
assert bpy.ops.orchestrator.send_selected.poll() is True
assert ob._send_label(bpy.context) == "Send Groom (.groom)", ob._send_label(bpy.context)

# Selecting the scalp mesh itself must export as mesh (.glb), not groom
scalp.select_set(True)
bpy.context.view_layer.objects.active = scalp
assert ob._groomlab_scalps([scalp], scalp) == (None, [])
assert ob._send_label(bpy.context) == "Send Mesh (.glb)", ob._send_label(bpy.context)

# Unselectable non-GroomLab object as active_object must NOT enable Send
bpy.ops.mesh.primitive_cube_add(size=0.1)
plain_mesh = bpy.context.active_object
plain_mesh.hide_select = True
for o in bpy.data.objects:
    o.select_set(False)
bpy.context.view_layer.objects.active = plain_mesh
assert ob._target_objects(bpy.context) == [], ob._target_objects(bpy.context)
assert bpy.ops.orchestrator.send_selected.poll() is False
bpy.data.objects.remove(plain_mesh)

gl_mod.save_groom(scalp, {str(groom_path)!r}, up_axis="Y", merge=False)
assert os.path.isfile({str(groom_path)!r})

# Create a 2-group (primary + fringe) hierarchy groom and a no-HairColor variant
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.preferences.addon_enable(module="bl_ext.system.groomlab")
bpy.ops.mesh.primitive_uv_sphere_add(radius=0.1)
scalp_h = bpy.context.active_object
groom.create_groom(bpy.context, scalp_h, preset="hair_basics", guide_count=8, guides="hierarchy")
rt_h = groom.ensure(scalp_h)
process.call("guides_edit", session=rt_h.session, op="add_group", name="fringe")
gg_h = process.call("get_guides", session=rt_h.session, source="hierarchy", pose="rest")
ids_h = process.client().array(gg_h["arrays"]["ids"]).tolist()
process.call("guides_edit", session=rt_h.session, op="move_to_group", ids=ids_h[:3], group="fringe")
groom.evaluate(scalp_h, rt_h, "preview")
groom.save_groom(scalp_h, {str(two_group_path)!r}, up_axis="Y", merge=False)

# Remove HairColor node and save variant to test appearance/diffuse_color fallback
g_doc = process.call("get_graph", session=rt_h.session)["graph"]
g_doc["nodes"] = [n for n in g_doc["nodes"] if n["name"] != "color"]
new_conns = []
for conn in g_doc["connections"]:
    if conn["to"] == "color":
        continue
    if conn["from"] == "color":
        conn = dict(conn, **{{"from": "noise"}})
    new_conns.append(conn)
g_doc["connections"] = new_conns
process.call("set_graph", session=rt_h.session, graph=g_doc)
groom.evaluate(scalp_h, rt_h, "preview")
groom.save_groom(scalp_h, {str(no_color_path)!r}, up_axis="Y", merge=False)

# Reset to a fresh empty scene and import via bridge _import
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.preferences.addon_enable(module="bl_ext.system.groomlab")
addon_utils.enable("orchestrator_bridge", default_set=True)
ob.S.key_file = os.path.join(tempfile.mkdtemp(), "keys.json")
bpy.context.scene.cursor.location = (2.5, -1.0, 0.5)

tmp_in = os.path.join(tempfile.mkdtemp(), "sample.groom")
shutil.copy({str(groom_path)!r}, tmp_in)
ob._import({{"request_id": "r1", "asset": {{"id": "groom1", "format": "groom", "kind": "mesh", "filename": "sample.groom", "project_name": "test"}}}}, tmp_in)

imported = [o for o in bpy.data.objects if o.get("orch_asset_id") == "groom1"]
scalps_imp = [o for o in imported if getattr(getattr(o, "groomlab", None), "role", "NONE") == "SCALP"]
hairs_imp = [o for o in imported if getattr(getattr(o, "groomlab", None), "role", "NONE") == "HAIR"]
assert len(scalps_imp) == 1 and len(hairs_imp) == 1, imported
assert len(hairs_imp[0].data.curves) > 0, "imported GroomLab hair has 0 strands"
assert np.allclose(scalps_imp[0].location, (2.5, -1.0, 0.5), atol=1e-4), scalps_imp[0].location

# Move scalp and test replace-in-place
scalps_imp[0].location = (5.0, 1.0, 0.0)
bpy.context.view_layer.update()
tmp_in2 = os.path.join(tempfile.mkdtemp(), "sample2.groom")
shutil.copy({str(groom_path)!r}, tmp_in2)
ob._import({{"request_id": "r2", "asset": {{"id": "groom1", "format": "groom", "kind": "mesh", "filename": "sample.groom", "project_name": "test"}}}}, tmp_in2)
scalps_rep = [o for o in bpy.data.objects if o.get("orch_asset_id") == "groom1" and getattr(getattr(o, "groomlab", None), "role", "NONE") == "SCALP"]
assert len(scalps_rep) == 1
assert np.allclose(scalps_rep[0].location, (5.0, 1.0, 0.0), atol=1e-4), scalps_rep[0].location
groom.forget_all()
print("BLENDER GROOMLAB BRIDGE OK")
"""
    env = {**os.environ, "BLENDER_USER_SCRIPTS": str(scripts_dir), "BLENDER_USER_CONFIG": str(cfg_dir)}
    proc = subprocess.run(
        [BLENDER, "-b", "--factory-startup", "--python-exit-code", "1", "--python-expr", blender_script],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0 and "BLENDER GROOMLAB BRIDGE OK" in proc.stdout, (proc.stdout, proc.stderr)

    data = groom_path.read_bytes()
    assert is_groom(data)
    mime, kind = resolve_upload(data, "application/octet-stream")
    assert mime == GROOM_MIME and kind == AssetKind.mesh, (mime, kind)

    glb, info = groom_to_glb(data)
    assert glb[:4] == b"glTF"
    assert any(p["kind"] == "mesh" for p in info["parts"]), info["parts"]
    hair_parts = [p for p in info["parts"] if p["kind"] == "curves"]
    assert hair_parts and hair_parts[0]["strands"] > 0 and hair_parts[0].get("has_color") is True, info["parts"]
    hair_node_idx = next(i for i, p in enumerate(info["parts"]) if p["kind"] == "curves")
    gl_extras = _extract_glb_extras(glb, hair_node_idx)
    assert gl_extras.get("has_color") is True and len(gl_extras.get("group_color", [])) == 3, gl_extras
    gl_cols = _extract_glb_attr(glb, hair_node_idx, "COLOR_0")
    assert len(gl_cols) > 0 and float(gl_cols.max()) > 1e-6
    assert info["source"]["format"] == "groomlab", info["source"]

    ue_abc = groom_to_ue_abc(data)
    assert ue_abc.startswith(b"Ogawa\xff") and b"groom_version_major" in ue_abc
    aglb, ainfo = abc_to_glb(ue_abc)
    assert ainfo["source"]["unreal_groom"] is True, ainfo["source"]
    assert ainfo["parts"][0].get("has_color") is True, ainfo["parts"]
    ag_cols = _extract_glb_attr(aglb, 0, "COLOR_0")
    assert len(ag_cols) > 0 and float(ag_cols.max()) > 1e-6
    # Check hair GLB is upright (Y in Y-up viewer spans up to ~0.3m, not lying sideways at -Z)
    hair_pts = _extract_glb_positions(aglb, mesh_index=0)
    assert hair_pts[:, 1].max() > 0.05, f"Expected upright Y-up hair, got max Y={hair_pts[:, 1].max()}"

    # 2-group (primary + fringe) GroomLab preview + EEVEE viewport color calibration
    two_glb, two_info = groom_to_glb(two_group_path.read_bytes())
    two_curves = [p for p in two_info["parts"] if p["kind"] == "curves"]
    assert len(two_curves) == 2, two_info["parts"]
    assert {p["name"] for p in two_curves} == {"primary", "fringe"}, two_curves
    assert all(p.get("has_color") is True for p in two_curves), two_curves
    two_curve_idxs = [i for i, p in enumerate(two_info["parts"]) if p["kind"] == "curves"]
    grp_cols = [_extract_glb_extras(two_glb, i).get("group_color") for i in two_curve_idxs]
    assert grp_cols[0] != grp_cols[1], grp_cols
    col_attr = _extract_glb_attr(two_glb, two_curve_idxs[0], "COLOR_0")
    assert float(col_attr.mean()) > 0.03, f"Expected EEVEE-calibrated viewport color >0.03, got {col_attr.mean()}"

    # No-HairColor variant must still split into 2 groups and preserve fallback color
    nc_glb, nc_info = groom_to_glb(no_color_path.read_bytes())
    nc_curves = [p for p in nc_info["parts"] if p["kind"] == "curves"]
    assert len(nc_curves) == 2 and {p["name"] for p in nc_curves} == {"primary", "fringe"}, nc_info["parts"]
    assert all(p.get("has_color") is True for p in nc_curves), nc_curves

    shutil.rmtree(tmp, ignore_errors=True)
    print("Part A & B OK!")


def test_part_c_ugrm_to_abc():
    print("--- Part C: Unreal UGRM -> PyAlembic .abc -> Viewer GLB & Blender import ---")
    ugrm_bytes, expected_tips = _build_ugrm_v1()
    assert is_ue_groom_binary(ugrm_bytes)

    abc_bytes = ue_groom_to_abc(ugrm_bytes)
    assert abc_bytes.startswith(b"Ogawa\xff")
    assert b"groom_version_major" in abc_bytes

    tmp = tempfile.mkdtemp(prefix="orch_ugrm_rt_")
    abc_path = Path(tmp) / "ue_groom.abc"
    abc_path.write_bytes(abc_bytes)

    # Read back with PyAlembic and verify every groom_* attribute
    from alembic.Abc import IArchive, WrapExistingFlag
    from alembic.AbcGeom import ICurves

    ar = IArchive(str(abc_path))
    top = ar.getTop()
    assert top.getNumChildren() == 2, top.getNumChildren()

    g0 = ICurves(top.getChild(0), WrapExistingFlag.kWrapExisting).getSchema()
    uprops = g0.getUserProperties()
    uprop_names = {uprops.getPropertyHeader(i).getName() for i in range(uprops.getNumProperties())}
    assert {"groom_tool", "groom_version_major", "groom_version_minor"}.issubset(uprop_names), uprop_names

    arb0 = g0.getArbGeomParams()
    arb0_names = {arb0.getPropertyHeader(i).getName() for i in range(arb0.getNumProperties())}
    expected_attrs = {
        "groom_group_id",
        "groom_group_name",
        "groom_root_uv",
        "groom_color",
        "groom_roughness",
        "groom_ao",
        "groom_guide",
        "groom_id",
        "groom_closest_guides",
        "groom_guide_weights",
    }
    assert expected_attrs.issubset(arb0_names), arb0_names
    assert list(g0.getValue().getCurvesNumVertices()) == [3, 3, 3, 3]

    g1 = ICurves(top.getChild(1), WrapExistingFlag.kWrapExisting).getSchema()
    assert list(g1.getValue().getCurvesNumVertices()) == [3, 3], "1-point strand should have been filtered"

    # Viewer GLB conversion + orientation + COLOR_0 check
    glb, info = abc_to_glb(abc_bytes)
    assert info["source"]["unreal_groom"] is True, info["source"]
    assert all(p.get("has_color") is True for p in info["parts"]), info["parts"]
    ex0 = _extract_glb_extras(glb, 0)
    ex1 = _extract_glb_extras(glb, 1)
    assert ex0.get("has_color") is True and len(ex0.get("group_color", [])) == 3, ex0
    assert ex1.get("has_color") is True and len(ex1.get("group_color", [])) == 3, ex1
    assert ex0["group_color"] != ex1["group_color"]
    idx_main = next(i for i, p in enumerate(info["parts"]) if p["name"] == "Scalp_Main")
    idx_bangs = next(i for i, p in enumerate(info["parts"]) if p["name"] == "Bangs_Extra")
    col_main = _extract_glb_attr(glb, idx_main, "COLOR_0")
    col_bangs = _extract_glb_attr(glb, idx_bangs, "COLOR_0")
    assert np.allclose(col_main, [0.8, 0.3, 0.1], atol=1e-4), col_main[:2]
    assert np.allclose(col_bangs, [0.2, 0.5, 0.9], atol=1e-4), col_bangs[:2]
    pts_0 = _extract_glb_positions(glb, 0) / 100.0
    pts_1 = _extract_glb_positions(glb, 1) / 100.0
    all_pts = np.vstack([pts_0, pts_1])
    for tip in expected_tips:
        want_y_up = np.array([tip[0], tip[2], -tip[1]], dtype=np.float32)
        dist = np.min(np.linalg.norm(all_pts - want_y_up, axis=1))
        assert dist < 1e-3, f"tip {tip} -> {want_y_up} missing in viewer GLB (min dist={dist})"

    # Blender bridge import orientation check
    scripts_dir = Path(tmp) / "scripts" / "addons"
    cfg_dir = Path(tmp) / "config"
    scripts_dir.mkdir(parents=True)
    cfg_dir.mkdir(parents=True)
    os.symlink(BACKEND / "app" / "bridge_plugins" / "blender" / "orchestrator_bridge", scripts_dir / "orchestrator_bridge")

    check_blender = f"""
import sys
sys.path.insert(0, {str(scripts_dir)!r})
import bpy, addon_utils, os, shutil, tempfile, numpy as np
addon_utils.enable("orchestrator_bridge", default_set=True)
import orchestrator_bridge as ob
for o in list(bpy.data.objects): bpy.data.objects.remove(o)
ob.S.key_file = os.path.join(tempfile.mkdtemp(), "k.json")
tmp_abc = os.path.join(tempfile.mkdtemp(), "ue.abc")
shutil.copy({str(abc_path)!r}, tmp_abc)
ob._import({{"request_id": "u1", "asset": {{"id": "ue1", "format": "abc", "kind": "mesh", "filename": "ue.abc", "project_name": "t"}}}}, tmp_abc)
bpy.context.view_layer.update()
imps = [o for o in bpy.data.objects if o.get("orch_asset_id") == "ue1" and o.type == "CURVES"]
assert len(imps) == 2, imps
world_pts = []
for imp in imps:
    m = np.array(imp.matrix_world)
    p = np.empty(len(imp.data.points) * 3, np.float32)
    imp.data.points.foreach_get("position", p)
    w = p.reshape(-1, 3) @ m[:3, :3].T + m[:3, 3]
    world_pts.append(w)
world_pts = np.vstack(world_pts)
expected_tips = np.array({expected_tips.tolist()!r}, dtype=np.float32)
for tip in expected_tips:
    dist = np.min(np.linalg.norm(world_pts - tip, axis=1))
    assert dist < 1e-4, (tip, dist, world_pts)
print("UE GROOM BLENDER IMPORT OK")
"""
    env = {**os.environ, "BLENDER_USER_SCRIPTS": str(scripts_dir), "BLENDER_USER_CONFIG": str(cfg_dir)}
    proc = subprocess.run(
        [BLENDER, "-b", "--factory-startup", "--python-exit-code", "1", "--python-expr", check_blender],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0 and "UE GROOM BLENDER IMPORT OK" in proc.stdout, (proc.stdout, proc.stderr)

    shutil.rmtree(tmp, ignore_errors=True)
    print("Part C OK!")


def test_part_d_http_routes():
    print("--- Part D: HTTP upload, Unreal .groom->.abc download & plugin zip checks ---")
    tmp = tempfile.mkdtemp(prefix="orch_http_rt_")
    groom_file = Path(tmp) / "test.groom"
    subprocess.run(
        [
            BLENDER,
            "-b",
            "--factory-startup",
            "--python-expr",
            f"""
import bpy
bpy.ops.preferences.addon_enable(module="bl_ext.system.groomlab")
from bl_ext.system.groomlab import groom
bpy.ops.mesh.primitive_uv_sphere_add(radius=0.1)
s = bpy.context.active_object
groom.create_groom(bpy.context, s, preset="hair_basics", guide_count=6, guides="flat")
groom.flush()
groom.save_groom(s, {str(groom_file)!r})
groom.forget_all()
""",
        ],
        check=True,
        capture_output=True,
        timeout=90,
    )

    child_code = f"""
import asyncio, io, json, sys, zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, {str(BACKEND)!r})
sys.path.insert(0, {str(ROOT / 'scripts')!r})

from groom_bridge_roundtrip_test import _build_ugrm_v1
from app.core.bridge import hash_key, hub, new_device_key
from app.core.mesh_view import mesh_view_path
from app.db.base import Base, async_session_maker, engine
from app.db.models import BridgeDevice
from app.main import app

async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

asyncio.run(init_db())

headers = {{"Authorization": "Bearer test-token"}}
ugrm_bytes, _ = _build_ugrm_v1()
groom_bytes = Path({str(groom_file)!r}).read_bytes()

with TestClient(app) as client:
    rb = client.get("/api/bridge/plugins/blender.zip", headers=headers)
    assert rb.status_code == 200, rb.text
    zb = zipfile.ZipFile(io.BytesIO(rb.content))
    assert "__init__.py" in zb.namelist() and "1.3.1" in zb.read("__init__.py").decode()

    ru = client.get("/api/bridge/plugins/unreal.zip", headers=headers)
    assert ru.status_code == 200, ru.text
    zu = zipfile.ZipFile(io.BytesIO(ru.content))
    assert "OrchestratorBridge/OrchestratorBridge.uplugin" in zu.namelist()
    assert '"HairStrands"' in zu.read("OrchestratorBridge/OrchestratorBridge.uplugin").decode()

    rp = client.post("/api/projects", json={{"name": "ugrm http test"}}, headers=headers)
    assert rp.status_code in (200, 201), rp.text
    pid = rp.json()["id"]

    dev_key = new_device_key()
    async def add_dev():
        async with async_session_maker() as db:
            dev = BridgeDevice(
                app="unreal",
                name="ugrm-test-ue",
                key_hash=hash_key(dev_key),
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
            db.add(dev)
            await db.commit()
            await db.refresh(dev)
            return str(dev.id)
    dev_id = asyncio.run(add_dev())

    try:
        up = client.post(
            "/api/bridge/device/upload",
            headers={{"Authorization": f"Bearer {{dev_key}}"}},
            data={{"project_id": pid, "place": "false", "groom": "true", "source_path": "/Game/Hair/TestGroom"}},
            files={{"file": ("TestGroom.uegroom", ugrm_bytes, "application/x-ue-groom")}},
        )
        assert up.status_code == 201, up.text
        asset = up.json()["asset"]
        assert asset["mesh_format"] == "abc", asset
        assert asset["meta"].get("groom") is True, asset["meta"]

        up_gl = client.post(
            "/api/bridge/device/upload",
            headers={{"Authorization": f"Bearer {{dev_key}}"}},
            data={{"project_id": pid, "place": "false", "source_path": "scene.blend:Sphere"}},
            files={{"file": ("Sphere.groom", groom_bytes, "application/x-groomlab")}},
        )
        assert up_gl.status_code == 201, up_gl.text
        gl_asset = up_gl.json()["asset"]
        assert gl_asset["mesh_format"] == "groom" and gl_asset["kind"] == "mesh", gl_asset

        hub.offered.setdefault(dev_id, set()).add(gl_asset["id"])
        dl = client.get(
            f"/api/bridge/device/assets/{{gl_asset['id']}}/file?format=abc",
            headers={{"Authorization": f"Bearer {{dev_key}}"}},
        )
        assert dl.status_code == 200, dl.text
        assert dl.content.startswith(b"Ogawa\\xff") and b"groom_version_major" in dl.content

        # Regression check for cold-cache mesh_view_path()
        built_path = asyncio.run(mesh_view_path("cold-groom-key", lambda: groom_bytes, "application/x-groomlab"))
        assert built_path.is_file() and built_path.read_bytes()[:4] == b"glTF", built_path
    finally:
        client.delete(f"/api/bridge/devices/{{dev_id}}", headers=headers)
        client.delete(f"/api/projects/{{pid}}", headers=headers)

print("PART_D_OK")
"""
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp}/test.db",
        "MEDIA_DIR": f"{tmp}/media",
        "CACHE_DIR": f"{tmp}/cache",
        "API_TOKEN": "test-token",
    }
    try:
        proc = subprocess.run(
            [sys.executable, "-c", child_code],
            env=env,
            cwd=str(tmp),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0 and "PART_D_OK" in proc.stdout, (proc.stdout, proc.stderr)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("Part D OK!")


if __name__ == "__main__":
    test_part_a_and_b_groomlab()
    test_part_c_ugrm_to_abc()
    test_part_d_http_routes()
    print("ALL GROOM BRIDGE ROUNDTRIP TESTS OK")
