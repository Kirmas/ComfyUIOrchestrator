"""The companion's self-update against broken or odd downloads.   python3 scripts/pc_updater_test.py"""
import io
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

PLUGINS = Path(__file__).resolve().parents[1] / "backend/app/bridge_plugins"
tmp = Path(tempfile.mkdtemp())
here = tmp / "OrchestratorPC"
shutil.copytree(PLUGINS / "pc/OrchestratorPC", here, ignore=shutil.ignore_patterns("__pycache__"))
shutil.copy(PLUGINS / "blender/orchestrator_bridge/wsclient.py", here)
sys.path.insert(0, str(here))
import updater  # noqa: E402
from common import Config  # noqa: E402

good = {p.name: p.read_bytes() for p in here.iterdir() if p.is_file()}
said = []


def run(**changed):
    files = {**good, **{k.replace("_dot_", "."): v for k, v in changed.items()}}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n, d in files.items():
            zf.writestr("OrchestratorPC/" + n, d)
    updater.call = lambda *a, **k: (buf.getvalue(), {})
    said.clear()
    try:
        return updater.update(Config(tmp / "data"), said.append)
    except (ValueError, SyntaxError) as exc:
        return str(exc)


def untouched():
    return all((here / n).read_bytes() == d for n, d in good.items())


assert run() is False and not said
assert "does not start" in run(companion_dot_py=b"import nothing_like_this") and untouched()
assert "syntax" in run(pc_tools_dot_py=b"def (").lower() and untouched()
assert "unexpected" in run(**{"../evil.py": b"x"}) and not (tmp / "evil.py").exists()
assert run(start_dot_cmd=b"new") is False and "start.cmd" in said[0] and untouched()
assert run(README_dot_txt=b"new", extra_dot_py=b"x = 1") is True
assert (here / "README.txt").read_bytes() == b"new" and (here / "extra.py").is_file() and not (tmp / "data/update").exists()
shutil.rmtree(tmp)
print("ALL OK")
