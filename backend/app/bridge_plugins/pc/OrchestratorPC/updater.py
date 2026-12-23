"""Keeps this program the same as the one the orchestrator serves.

Asked on every connection (a deploy there drops it, so that is when a new one
appears) and after every turn. The files are compared, not a version number.
"""
import io
import os
import re
import shutil
import subprocess
import sys
import zipfile

from common import HERE, Config, call

RESTART = 75  # start.cmd runs the program again on this exit code
FOLDER = "OrchestratorPC/"
LAUNCHER = "start.cmd"  # cmd reads it while it runs, so it can't be replaced under it


def _differs(name: str, data: bytes) -> bool:
    path = HERE / name
    return not path.is_file() or path.read_bytes() != data


def update(cfg: Config, log) -> bool:
    """True when newer files were put in place and a restart is due."""
    served, _ = call(cfg, "GET", "/api/bridge/device/agent/program", raw=True)
    with zipfile.ZipFile(io.BytesIO(served)) as zf:
        files = {n[len(FOLDER):]: zf.read(n) for n in zf.namelist()}
    if "companion.py" not in files or not all(re.fullmatch(r"\w[\w.-]*", n) for n in files):
        raise ValueError("unexpected files in the update")
    new = {n: d for n, d in files.items() if _differs(n, d)}
    if new.pop(LAUNCHER, None):
        log("start.cmd itself has changed: download this program again when convenient.")
    if not new:
        return False
    log("The orchestrator has a newer version of this program, updating...")
    trial = cfg.data / "update"
    shutil.rmtree(trial, ignore_errors=True)
    trial.mkdir(parents=True)
    for name, data in files.items():
        (trial / name).write_bytes(data)
        if name.endswith(".py"):
            compile(data, name, "exec")
    # A version that can't even start must not replace one that works: nobody may be at the PC.
    test = subprocess.run([sys.executable, "-X", "utf8", str(trial / "companion.py"), "--version"],
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    if test.returncode:
        raise ValueError("the new version does not start: " + (test.stderr.strip().splitlines() or ["?"])[-1])
    for name in sorted(new, key=lambda n: n == "companion.py"):
        os.replace(trial / name, HERE / name)
    shutil.rmtree(trial, ignore_errors=True)
    return True
