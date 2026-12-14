"""GroomLab (.groom) -> GLB (viewer) or Unreal Groom (.abc) through background Blender.

A GroomLab `.groom` file is a JSON document containing the node graph, guides,
and scalp mesh. The original `.groom` is stored untouched (`kind=mesh`, mime
`application/x-groomlab`) so Blender can reopen and continue editing it; the 3D
viewer gets a GLB rendition built via `blender_groom_to_glb.py`, and sending a
`.groom` to Unreal converts it on demand to an Unreal Groom `.abc`.
"""

import subprocess
import tempfile
from pathlib import Path

from app.core.blender import find_blender_binary
from app.core.blender_convert import _ONE_AT_A_TIME, _TIMEOUT_S, run_converter

GROOM_MIME = "application/x-groomlab"
_SCRIPT = Path(__file__).with_name("blender_groom_to_glb.py")


def is_groom(data: bytes) -> bool:
    """Fast O(1) sniff for GroomLab `.groom` JSON files."""
    head = data[:65536].lstrip(b" \t\r\n\xef\xbb\xbf")
    if not head.startswith(b"{"):
        return False
    tail = data[-65536:] if len(data) > 65536 else b""
    return (b'"groomlab.groom"' in head or b'"groomlab.groom"' in tail) and (
        b'"format"' in head or b'"format"' in tail
    )


def groom_to_glb(data: bytes, in_place: bool = False) -> tuple[bytes, dict]:
    """(GLB bytes, info). `in_place` has no meaning here and is ignored."""
    return run_converter(_SCRIPT, data, ".groom", "GroomLab groom")


def groom_to_ue_abc(data: bytes) -> bytes:
    """Convert a GroomLab `.groom` file to an Unreal Groom `.abc` via background Blender."""
    blender = find_blender_binary()
    if blender is None:
        raise ValueError("Blender is not installed, so a GroomLab groom can't be converted to Alembic")
    with tempfile.TemporaryDirectory(prefix="groom_abc_") as tmp:
        work = Path(tmp)
        in_path = work / "in.groom"
        out_path = work / "out.abc"
        in_path.write_bytes(data)
        cmd = [
            blender,
            "-b",
            "--factory-startup",
            "--python",
            str(_SCRIPT),
            "--",
            "--to-ue-abc",
            str(in_path),
            str(out_path),
        ]
        with _ONE_AT_A_TIME:
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=_TIMEOUT_S, cwd=tmp)
            except subprocess.TimeoutExpired:
                raise ValueError(f"the GroomLab groom took longer than {_TIMEOUT_S} s to convert to Alembic")
        if not out_path.is_file() or out_path.stat().st_size == 0:
            tail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
            raise ValueError("Blender could not convert this GroomLab groom to Alembic" + (f": {tail[0]}" if tail else ""))
        return out_path.read_bytes()
