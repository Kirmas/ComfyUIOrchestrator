"""Convert Unreal Groom binary (`UGRM`) to Unreal Groom Alembic (`.abc`) via PyAlembic.

Unreal Engine 5 does not ship a built-in `UGroomAsset` -> `.abc` exporter, so
the Unreal bridge plugin extracts lossless source hair data (`FHairDescription`)
using `HairStrandsCore` into a compact `UGRM` binary, and this module packs a
standard Ogawa `.abc` (`OCurves` + `groom_*` attributes) using PyAlembic in a
short-lived subprocess (keeping the 55 MB PyAlembic native libraries out of the
long-lived FastAPI process).
"""

import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

UGRM_MAGIC = b"UGRM"
_UGRM_VERSION = 1

FLAG_WIDTHS = 1 << 0
FLAG_ROOT_UVS = 1 << 1
FLAG_GUIDES = 1 << 2
FLAG_STRAND_IDS = 1 << 3
FLAG_CLOSEST_GUIDES = 1 << 4
FLAG_GUIDE_WEIGHTS = 1 << 5
FLAG_COLORS = 1 << 6
FLAG_ROUGHNESS = 1 << 7
FLAG_AO = 1 << 8

_DEFAULT_WIDTH_CM = 0.005
_PYALEMBIC_DIR = Path(__file__).resolve().parents[1] / "blender_addons" / "GroomExporter" / "PyAlembic"


def is_ue_groom_binary(data: bytes) -> bool:
    return data[:4] == UGRM_MAGIC


def _read_exact(buf: memoryview, offset: int, size: int) -> tuple[memoryview, int]:
    if offset + size > len(buf):
        raise ValueError(f"truncated UGRM payload at byte {offset} (need {size} bytes)")
    return buf[offset : offset + size], offset + size


def _read_array(buf: memoryview, offset: int, count: int, dtype: np.dtype) -> tuple[np.ndarray, int]:
    nbytes = int(count) * int(dtype.itemsize)
    chunk, offset = _read_exact(buf, offset, nbytes)
    arr = np.frombuffer(chunk, dtype=dtype).copy()
    return arr, offset


def parse_ugrm(data: bytes) -> list[dict]:
    """Parse and validate a `UGRM` v1 payload into a list of hair group dicts."""
    if len(data) < 12 or data[:4] != UGRM_MAGIC:
        raise ValueError("not a UGRM binary")
    magic, version, group_count = struct.unpack_from("<4sII", data, 0)
    if magic != UGRM_MAGIC or version != _UGRM_VERSION:
        raise ValueError(f"unsupported UGRM version {version}")
    if group_count == 0 or group_count > 1024:
        raise ValueError(f"invalid UGRM group count {group_count}")

    mv = memoryview(data)
    off = 12
    groups: list[dict] = []
    f32 = np.dtype("<f4")
    i32 = np.dtype("<i4")

    for idx in range(group_count):
        raw_len, off = _read_exact(mv, off, 4)
        name_len = struct.unpack("<I", raw_len)[0]
        if name_len > 4096:
            raise ValueError(f"invalid group name length {name_len}")
        raw_name, off = _read_exact(mv, off, name_len)
        name = bytes(raw_name).decode("utf-8", errors="replace").strip() or f"groom_{idx}"

        raw_hdr, off = _read_exact(mv, off, 16)
        group_id, num_strands, num_vertices, flags = struct.unpack("<iIII", raw_hdr)
        if num_strands == 0 or num_vertices < 2:
            raise ValueError(f"group '{name}' has no strands")

        num_verts, off = _read_array(mv, off, num_strands, i32)
        if (num_verts < 0).any() or int(num_verts.sum()) != num_vertices:
            raise ValueError(f"group '{name}' strand vertex counts do not sum to {num_vertices}")

        positions, off = _read_array(mv, off, num_vertices * 3, f32)
        positions = positions.reshape(num_vertices, 3)

        widths = None
        if flags & FLAG_WIDTHS:
            widths, off = _read_array(mv, off, num_vertices, f32)
        root_uvs = None
        if flags & FLAG_ROOT_UVS:
            root_uvs, off = _read_array(mv, off, num_strands * 2, f32)
            root_uvs = root_uvs.reshape(num_strands, 2)
        guides = None
        if flags & FLAG_GUIDES:
            guides, off = _read_array(mv, off, num_strands, i32)
        strand_ids = None
        if flags & FLAG_STRAND_IDS:
            strand_ids, off = _read_array(mv, off, num_strands, i32)
        closest_guides = None
        if flags & FLAG_CLOSEST_GUIDES:
            closest_guides, off = _read_array(mv, off, num_strands * 3, i32)
            closest_guides = closest_guides.reshape(num_strands, 3)
        guide_weights = None
        if flags & FLAG_GUIDE_WEIGHTS:
            guide_weights, off = _read_array(mv, off, num_strands * 3, f32)
            guide_weights = guide_weights.reshape(num_strands, 3)
        colors = None
        if flags & FLAG_COLORS:
            colors, off = _read_array(mv, off, num_vertices * 3, f32)
            colors = colors.reshape(num_vertices, 3)
        roughness = None
        if flags & FLAG_ROUGHNESS:
            roughness, off = _read_array(mv, off, num_vertices, f32)
        ao = None
        if flags & FLAG_AO:
            ao, off = _read_array(mv, off, num_vertices, f32)

        # Unreal crashes on 1-point curves, so strip any degenerate < 2-point strands cleanly.
        keep_strand = num_verts >= 2
        if not keep_strand.any():
            continue
        if not keep_strand.all():
            keep_vert = np.repeat(keep_strand, num_verts)
            num_verts = num_verts[keep_strand]
            positions = positions[keep_vert]
            if widths is not None:
                widths = widths[keep_vert]
            if root_uvs is not None:
                root_uvs = root_uvs[keep_strand]
            if guides is not None:
                guides = guides[keep_strand]
            if strand_ids is not None:
                strand_ids = strand_ids[keep_strand]
            if closest_guides is not None:
                closest_guides = closest_guides[keep_strand]
            if guide_weights is not None:
                guide_weights = guide_weights[keep_strand]
            if colors is not None:
                colors = colors[keep_vert]
            if roughness is not None:
                roughness = roughness[keep_vert]
            if ao is not None:
                ao = ao[keep_vert]

        groups.append(
            {
                "name": name,
                "group_id": int(group_id),
                "num_verts": num_verts,
                "positions": positions,
                "widths": widths,
                "root_uvs": root_uvs,
                "guides": guides,
                "strand_ids": strand_ids,
                "closest_guides": closest_guides,
                "guide_weights": guide_weights,
                "colors": colors,
                "roughness": roughness,
                "ao": ao,
            }
        )

    if not groups:
        raise ValueError("groom has no valid strands with >= 2 vertices")
    return groups


def _safe_abc_name(name: str, used: set[str], idx: int) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or f"groom_{idx}"
    cand = clean
    n = 1
    while cand in used:
        n += 1
        cand = f"{clean}_{n}"
    used.add(cand)
    return cand


def _write_abc(in_path: str, out_path: str) -> None:
    if not _PYALEMBIC_DIR.is_dir():
        raise RuntimeError(f"PyAlembic missing at {_PYALEMBIC_DIR}")
    if str(_PYALEMBIC_DIR) not in sys.path:
        sys.path.insert(0, str(_PYALEMBIC_DIR))

    import imathnumpy
    from alembic.Abc import (
        CreateArchiveWithInfo,
        Float32TPTraits,
        Int32TPTraits,
        OFloatArrayProperty,
        OInt16Property,
        OInt32ArrayProperty,
        OStringArrayProperty,
        OStringProperty,
        OV2fArrayProperty,
        OV3fArrayProperty,
        OV3iArrayProperty,
        StringTPTraits,
        V2fTPTraits,
        V3fTPTraits,
        V3iTPTraits,
    )
    from alembic.AbcCoreAbstract import MetaData
    from alembic.AbcGeom import (
        BasisType,
        CurvePeriodicity,
        CurveType,
        GeometryScope,
        OCurves,
        OCurvesSchemaSample,
        OFloatGeomParamSample,
        ON3fGeomParamSample,
        OV2fGeomParamSample,
    )

    groups = parse_ugrm(Path(in_path).read_bytes())

    def to_abc_array(traits, np_arr: np.ndarray):
        abc_arr = traits.arrayType(int(len(np_arr)))
        np.copyto(imathnumpy.arrayToNumpy(abc_arr), np_arr)
        return abc_arr

    meta_cs = MetaData()
    meta_cs.set("geoScope", "con")
    meta_vs = MetaData()
    meta_vs.set("geoScope", "vtx")
    meta_us = MetaData()
    meta_us.set("geoScope", "uni")

    oarch = CreateArchiveWithInfo(out_path, "ComfyUI Orchestrator", "Orchestrator UE Groom")
    top = oarch.getTop()
    used_names: set[str] = set()

    for idx, g in enumerate(groups):
        obj_name = _safe_abc_name(g["name"], used_names, idx)
        curves_obj = OCurves(top, obj_name)
        schema = curves_obj.getSchema()

        if idx == 0:
            uprops = schema.getUserProperties()
            OStringProperty(uprops, "groom_tool", meta_cs).setValue("ComfyUI Orchestrator UE Groom")
            OInt16Property(uprops, "groom_version_major", meta_cs).setValue(1)
            OInt16Property(uprops, "groom_version_minor", meta_cs).setValue(5)

        arb = schema.getArbGeomParams()
        gid_arr = Int32TPTraits.arrayType(1)
        gid_arr[0] = g["group_id"]
        OInt32ArrayProperty(arb, "groom_group_id", meta_cs).setValue(gid_arr)

        gname_arr = StringTPTraits.arrayType(1)
        gname_arr[0] = g["name"]
        OStringArrayProperty(arb, "groom_group_name", meta_cs).setValue(gname_arr)

        samp_uvs = OV2fGeomParamSample()
        if g["root_uvs"] is not None:
            abc_uvs = to_abc_array(V2fTPTraits, g["root_uvs"])
            OV2fArrayProperty(arb, "groom_root_uv", meta_us).setValue(abc_uvs)
            samp_uvs = OV2fGeomParamSample(abc_uvs, GeometryScope.kUniformScope)

        if g["colors"] is not None:
            OV3fArrayProperty(arb, "groom_color", meta_vs).setValue(to_abc_array(V3fTPTraits, g["colors"]))
        if g["roughness"] is not None:
            OFloatArrayProperty(arb, "groom_roughness", meta_vs).setValue(to_abc_array(Float32TPTraits, g["roughness"]))
        if g["ao"] is not None:
            OFloatArrayProperty(arb, "groom_ao", meta_vs).setValue(to_abc_array(Float32TPTraits, g["ao"]))
        if g["guides"] is not None:
            OInt32ArrayProperty(arb, "groom_guide", meta_us).setValue(to_abc_array(Int32TPTraits, g["guides"]))
        if g["strand_ids"] is not None:
            OInt32ArrayProperty(arb, "groom_id", meta_us).setValue(to_abc_array(Int32TPTraits, g["strand_ids"]))
        if g["closest_guides"] is not None:
            OV3iArrayProperty(arb, "groom_closest_guides", meta_us).setValue(
                to_abc_array(V3iTPTraits, g["closest_guides"])
            )
        if g["guide_weights"] is not None:
            OV3fArrayProperty(arb, "groom_guide_weights", meta_us).setValue(
                to_abc_array(V3fTPTraits, g["guide_weights"])
            )

        num_verts = g["num_verts"]
        positions = g["positions"]
        widths = g["widths"]
        if widths is None:
            widths = np.full(len(positions), _DEFAULT_WIDTH_CM, dtype=np.float32)

        abc_verts = to_abc_array(V3fTPTraits, positions)
        abc_num_verts = to_abc_array(Int32TPTraits, num_verts)
        abc_widths = to_abc_array(Float32TPTraits, widths)
        samp_width = OFloatGeomParamSample(abc_widths, GeometryScope.kVertexScope)

        sample = OCurvesSchemaSample(
            abc_verts,
            abc_num_verts,
            CurveType.kLinear,
            CurvePeriodicity.kNonPeriodic,
            samp_width,
            samp_uvs,
            ON3fGeomParamSample(),
            BasisType.kNoBasis,
        )
        schema.set(sample)


def ue_groom_to_abc(data: bytes) -> bytes:
    """Convert `UGRM` binary bytes to an Unreal Groom `.abc` file (bytes)."""
    # Validate early in-process before spawning a subprocess.
    parse_ugrm(data)
    with tempfile.TemporaryDirectory(prefix="ugrm_") as tmp:
        work = Path(tmp)
        in_path = work / "in.ugrm"
        out_path = work / "out.abc"
        in_path.write_bytes(data)

        proc = subprocess.run(
            [sys.executable, __file__, str(in_path), str(out_path)],
            capture_output=True,
            timeout=300,
        )
        if proc.returncode != 0 or not out_path.is_file():
            from app.core.blender import find_blender_binary

            blender = find_blender_binary()
            if blender is not None:
                proc = subprocess.run(
                    [blender, "-b", "--factory-startup", "--python", __file__, "--", str(in_path), str(out_path)],
                    capture_output=True,
                    timeout=300,
                )
        if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
            tail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
            raise ValueError("PyAlembic conversion failed" + (f": {tail[0]}" if tail else ""))
        return out_path.read_bytes()


if __name__ == "__main__":
    rest = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else sys.argv[1:]
    _write_abc(rest[0], rest[1])
