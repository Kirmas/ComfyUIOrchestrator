"""Small helper for persisting a single KEY=VALUE line into backend/.env.

Settings.model_config points pydantic-settings at this same file
(app/config.py's BASE_DIR / ".env"), and it's re-read from disk every time a
Settings() is constructed -- so rewriting the file here plus clearing
get_settings()'s lru_cache is enough to make a config change stick across
restarts *and* apply to the already-running process, with no separate
"write it somewhere else and reconcile on startup" step.
"""

import os
import tempfile
from pathlib import Path

from app.config import BASE_DIR

ENV_PATH = BASE_DIR / ".env"


def read_env_map(path: Path | None = None) -> dict[str, str]:
    """Parse KEY=VALUE lines from an env file (ignoring comments and blanks)."""
    target = path or ENV_PATH
    out: dict[str, str] = {}
    if not target.exists():
        return out
    for raw in target.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v
    return out


def set_env_vars(updates: dict[str, str], *, sync_environ: bool = False) -> None:
    """Atomically replace/append multiple KEY=VALUE lines in .env.

    Preserves every other line untouched, including comments and blank lines,
    and preserves existing file mode (or sets 0o600 if newly created). When
    ``sync_environ`` is True, also updates ``os.environ`` so pydantic-settings
    sees the new values immediately even when started via systemd
    ``EnvironmentFile=``.
    """
    lines: list[str] = []
    existing_mode: int | None = None
    if ENV_PATH.exists():
        existing_mode = ENV_PATH.stat().st_mode & 0o777
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.partition("=")[0].strip()
        if key in remaining:
            lines[i] = f"{key}={remaining.pop(key)}"

    for key, value in remaining.items():
        lines.append(f"{key}={value}")

    fd, tmp_path = tempfile.mkstemp(dir=str(ENV_PATH.parent), prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(tmp_path, existing_mode if existing_mode is not None else 0o600)
        os.replace(tmp_path, ENV_PATH)
    except BaseException:
        Path(tmp_path).unlink(missing_ok=True)
        raise

    if sync_environ:
        for key, value in updates.items():
            os.environ[key] = value


def set_env_var(key: str, value: str, *, sync_environ: bool = False) -> None:
    """Replace the line `key=...` in .env (any pre-existing casing/spacing of
    that one key), or append it if the key isn't present yet. Preserves every
    other line untouched, including comments and blank lines. Writes via a
    temp file + os.replace so a crash mid-write can never leave a half-written
    .env behind (the config every other setting -- API_TOKEN, DATABASE_URL --
    also lives in)."""
    set_env_vars({key: value}, sync_environ=sync_environ)
