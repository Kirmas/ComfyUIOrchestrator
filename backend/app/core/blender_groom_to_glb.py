"""Runs INSIDE a background Blender (never imported by the API):

    blender -b --factory-startup --python blender_groom_to_glb.py -- in.groom out.glb info.json
    blender -b --factory-startup --python blender_groom_to_glb.py -- --to-ue-abc in.groom out.abc

Loads a GroomLab `.groom` file using the installed GroomLab extension, then:
- default mode: writes a Y-up GLB + info.json for the 3D viewer (reusing
  `_hair_primitive` and `_mesh_primitives` from `blender_abc_to_glb.py`), or
- `--to-ue-abc`: exports the primary groom as an Unreal Groom `.abc` via
  `pipeline.export(scalp, "unrealGroom", out_abc)`.
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

import bpy
import numpy as np


def _enable_groomlab():
    system_repo = next((r for r in bpy.context.preferences.extensions.repos if r.module == "system"), None)
    if not system_repo or not os.path.isfile(os.path.join(system_repo.directory, "groomlab", "blender_manifest.toml")):
        raise SystemExit("GroomLab extension is not installed in Blender's system repository")
    bpy.ops.preferences.addon_enable(module="bl_ext.system.groomlab")
    from bl_ext.system.groomlab import groom, pipeline, process
    return groom, pipeline, process


def _abc_module():
    spec = importlib.util.spec_from_file_location("blender_abc_to_glb", Path(__file__).with_name("blender_abc_to_glb.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _groomlab_hair_colors(obj, eval_result: dict | None = None) -> tuple[np.ndarray | None, np.ndarray | None]:
    """Return (strand_colors, point_colors) as (N, 3) float32 viewport-calibrated RGB arrays."""
    # Map GroomLab Cycles/Arnold absorption RGB through EEVEE_CURVE so dark-brown pigment
    # renders at its true viewport appearance instead of near-black in the 3D viewer.
    eevee_curve = (
        (0.0, 0.042), (0.0007, 0.0485), (0.0019, 0.0572), (0.0043, 0.071),
        (0.0097, 0.0973), (0.0212, 0.141), (0.043, 0.213), (0.0766, 0.307),
        (0.137, 0.450), (0.219, 0.616), (0.370, 0.834), (1.0, 1.089),
    )
    try:
        from bl_ext.system.groomlab import shading
        eevee_curve = tuple(getattr(shading, "EEVEE_CURVE", eevee_curve))
    except Exception:
        pass
    xs = np.array([p[0] for p in eevee_curve], dtype=np.float32)
    ys = np.array([p[1] for p in eevee_curve], dtype=np.float32)

    for attr_name, is_point in (("groomlab_point_color", True), ("groomlab_color", False)):
        attr = obj.data.attributes.get(attr_name)
        if attr is None or len(attr.data) == 0:
            continue
        if attr.data_type == "FLOAT_COLOR":
            buf = np.empty(len(attr.data) * 4, dtype=np.float32)
            attr.data.foreach_get("color", buf)
            rgb = buf.reshape(-1, 4)[:, :3].copy()
        elif attr.data_type in ("FLOAT_VECTOR", "FLOAT2"):
            w = 3 if attr.data_type == "FLOAT_VECTOR" else 2
            buf = np.empty(len(attr.data) * w, dtype=np.float32)
            attr.data.foreach_get("vector", buf)
            rgb = buf.reshape(-1, w)[:, :3].copy()
        else:
            continue
        if float(np.max(rgb)) <= 1e-7:
            continue
        mapped = np.clip(np.interp(rgb, xs, ys), 0.0, 1.0).astype(np.float32)
        if is_point or attr.domain == "POINT":
            return None, mapped
        return mapped, None

    appearance = (eval_result or {}).get("appearance")
    if isinstance(appearance, (list, tuple)) and len(appearance) >= 3:
        arr = np.clip(np.array(appearance[:3], dtype=np.float32), 0.0, 1.0)
        if float(np.max(arr)) > 1e-7:
            return arr.reshape(1, 3), None
    mats = getattr(obj.data, "materials", None) or ()
    for mat in mats:
        if mat is not None and mat.get("groomlab"):
            dc = tuple(mat.diffuse_color)[:3]
            arr = np.clip(np.array(dc, dtype=np.float32), 0.0, 1.0)
            if float(np.max(arr)) > 1e-7:
                return arr.reshape(1, 3), None
    return None, None


def _groomlab_strand_groups(obj, scalp, eval_result: dict | None, groom, process) -> list[tuple[str, np.ndarray]]:
    """Return [(group_name, curve_indices)] when the groom has > 1 group, else []."""
    n_curves = len(obj.data.curves)
    if n_curves == 0:
        return []
    avail = {a.get("name") for a in ((eval_result or {}).get("attributesAvailable") or [])}
    if "groupId" in avail:
        try:
            rt = groom.ensure(scalp)
            ev = process.call("evaluate", session=rt.session, attributes=["groupId"])
            ref = ((ev.get("arrays") or {}).get("attributes") or {}).get("groupId")
            if ref is not None:
                vals = np.rint(process.client().array(ref).reshape(-1)).astype(np.int64)
                if len(vals) == n_curves:
                    uniq = np.unique(vals)
                    if len(uniq) > 1:
                        return [(f"group_{int(gid)}", np.nonzero(vals == gid)[0]) for gid in uniq]
        except Exception:
            pass

    try:
        rt = groom.ensure(scalp)
        ginfo = process.call("guides_info", session=rt.session)
        groups = ginfo.get("groups") or []
        non_empty = {g["name"] for g in groups if int(g.get("guides") or 0) > 0}
        has_non_empty_child = {g["parent"] for g in groups if g.get("parent") and g["name"] in non_empty}
        active_groups = [g["name"] for g in groups if g["name"] in non_empty and g["name"] not in has_non_empty_child]
        if len(active_groups) <= 1:
            return []

        gg = process.call("get_guides", session=rt.session, source="hierarchy", pose="rest")
        client = process.client()
        g_pts = np.asarray(client.array(gg["arrays"]["points"]), dtype=np.float32).reshape(-1, 3)
        g_cnts = np.asarray(client.array(gg["arrays"]["counts"]), dtype=np.int64)
        g_names = list(gg.get("groups") or [])
        if len(g_cnts) == 0 or len(g_names) != len(g_cnts):
            return []

        g_starts = np.zeros(len(g_cnts), dtype=np.int64)
        if len(g_cnts) > 1:
            g_starts[1:] = np.cumsum(g_cnts[:-1])
        active_idx = {name: i for i, name in enumerate(active_groups)}
        keep_mask = np.array([name in active_idx for name in g_names], dtype=bool)
        if not np.any(keep_mask):
            return []
        guide_roots = g_pts[g_starts[keep_mask]]
        guide_group_ids = np.array([active_idx[n] for n, k in zip(g_names, keep_mask) if k], dtype=np.int64)
        if len(np.unique(guide_group_ids)) <= 1:
            return []

        curves = obj.data
        positions = np.empty(len(curves.points) * 3, dtype=np.float32)
        curves.attributes["position"].data.foreach_get("vector", positions)
        positions = positions.reshape(-1, 3)
        offsets = np.empty(n_curves + 1, dtype=np.int32)
        curves.curve_offset_data.foreach_get("value", offsets)
        strand_roots = positions[offsets[:-1]]

        if len(guide_roots) <= 2048:
            g2 = np.sum(guide_roots * guide_roots, axis=1)[None, :]
            nearest = np.empty(n_curves, dtype=np.int64)
            chunk = 4096
            for s in range(0, n_curves, chunk):
                e = min(s + chunk, n_curves)
                sub = strand_roots[s:e]
                d = g2 - 2.0 * (sub @ guide_roots.T)
                nearest[s:e] = np.argmin(d, axis=1)
        else:
            from mathutils.kdtree import KDTree
            kd = KDTree(len(guide_roots))
            for gi, pt in enumerate(guide_roots):
                kd.insert(pt, gi)
            kd.balance()
            nearest = np.array([kd.find(pt)[1] for pt in strand_roots], dtype=np.int64)

        strand_group_ids = guide_group_ids[nearest]
        split = []
        for gi, gname in enumerate(active_groups):
            idx = np.nonzero(strand_group_ids == gi)[0]
            if len(idx) > 0:
                split.append((gname, idx))
        return split if len(split) > 1 else []
    except Exception:
        return []


def _shutdown_groomlab(groom, process):
    try:
        groom.forget_all()
    except Exception:
        pass
    try:
        stop = getattr(process, "stop", None)
        if callable(stop):
            stop()
    except Exception:
        pass


def main() -> None:
    rest = sys.argv[sys.argv.index("--") + 1:]
    to_ue_abc = len(rest) >= 1 and rest[0] == "--to-ue-abc"
    if to_ue_abc:
        src, dst = rest[1:3]
    else:
        src, dst, info_path = rest[:3]

    bpy.ops.wm.read_factory_settings(use_empty=True)
    groom, pipeline, process = _enable_groomlab()
    try:
        names = groom.groom_file_names(src)
        scalps = []
        hair_meta = {}
        first_eval = None
        for i in range(len(names)):
            scalp, _info, eval_r = groom.load_groom(bpy.context, src, scalp=None, index=i)
            scalps.append(scalp)
            if first_eval is None:
                first_eval = eval_r
            if scalp.groomlab.hair is not None:
                hair_meta[scalp.groomlab.hair.name] = (scalp, eval_r)

        if to_ue_abc:
            if not scalps:
                raise SystemExit("no groom found in this GroomLab file")
            avail = {a.get("name") for a in ((first_eval or {}).get("attributesAvailable") or [])}
            if "groupId" in avail:
                pipeline.export(scalps[0], "unrealGroom", dst, groups="groupId")
            else:
                pipeline.export(scalps[0], "unrealGroom", dst)
            if not os.path.isfile(dst) or os.path.getsize(dst) == 0:
                raise SystemExit("GroomLab unrealGroom export produced no file")
            return

        abc_mod = _abc_module()
        abc_mod._TO_VIEW = abc_mod._Z_UP_TO_Y_UP
        scene = bpy.context.scene
        depsgraph = bpy.context.evaluated_depsgraph_get()

        used_names = {o.name for o in bpy.data.objects if o.type == "MESH"}
        prims, parts = [], []
        hair_idx = 0
        for obj in bpy.data.objects:
            gl = getattr(obj, "groomlab", None)
            role = getattr(gl, "role", "NONE") if gl is not None else "NONE"
            if role == "GUIDES" or (obj.type == "CURVES" and obj.hide_render):
                continue
            if obj.type == "CURVES":
                scalp_obj, eval_r = hair_meta.get(obj.name, (None, None))
                strand_colors, point_colors = _groomlab_hair_colors(obj, eval_r)
                groups = _groomlab_strand_groups(obj, scalp_obj, eval_r, groom, process) if scalp_obj is not None else []
                if groups:
                    for gname, curve_indices in groups:
                        pname = f"{scalp_obj.name}_{gname}" if (len(scalps) > 1 or gname in used_names) else gname
                        while pname in used_names:
                            pname = f"{pname}_g"
                        used_names.add(pname)
                        group_color = abc_mod._HAIR_COLORS[hair_idx % len(abc_mod._HAIR_COLORS)]
                        result = abc_mod._hair_primitive(
                            obj,
                            depsgraph,
                            group_color,
                            strand_colors=strand_colors,
                            point_colors=point_colors,
                            curve_indices=curve_indices,
                            prim_name=pname,
                        )
                        if result:
                            prims.append(result[0])
                            parts.append(result[1])
                            hair_idx += 1
                else:
                    group_color = abc_mod._HAIR_COLORS[hair_idx % len(abc_mod._HAIR_COLORS)]
                    result = abc_mod._hair_primitive(
                        obj,
                        depsgraph,
                        group_color,
                        strand_colors=strand_colors,
                        point_colors=point_colors,
                    )
                    if result:
                        prims.append(result[0])
                        parts.append(result[1])
                        hair_idx += 1
            elif obj.type == "MESH":
                p, i = abc_mod._mesh_primitives(obj, depsgraph)
                prims += p
                parts += i

        if not prims:
            raise SystemExit("nothing drawable in this GroomLab file")

        Path(dst).write_bytes(abc_mod._glb_writer().write_glb(prims))
        fps = scene.render.fps / (scene.render.fps_base or 1.0)
        info = {
            "clips": [],
            "fps": round(fps, 3),
            "bones": 0,
            "has_mesh": any(p["kind"] == "mesh" for p in parts),
            "root_motion": False,
            "meshes": [{"name": p["name"], "vertices": p["vertices"]} for p in parts],
            "parts": parts,
            "source": {"format": "groomlab", "grooms": names},
        }
        Path(info_path).write_text(json.dumps(info))
    finally:
        _shutdown_groomlab(groom, process)


if __name__ == "__main__":
    main()
