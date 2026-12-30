"""Encrypted, compressed full cloud backup & 1-click restore (OneDrive + Google Drive).

Uses `rclone` for cloud transport (zero cost, no Azure/Google app registration
required when using `rclone authorize`), `zstd` (falling back to `gzip`) for
compression, and `backup_crypto` (Scrypt + chunked AES-256-GCM) for streaming
authenticated encryption before anything leaves the server.

Key invariants:
- Both providers (`onedrive` and `gdrive`) are supported simultaneously; a
  backup run uploads to every connected provider and failure on one never
  blocks the other.
- Retention is strictly clamped to `1 <= keep <= 2` archives per provider.
- Staging always happens outside `media_dir` (and on the big media disk when
  writable) so `storage_gc` and `media_dir_stats` never see temporary files,
  and the small root filesystem is never filled.
- Restore verifies download integrity, decryption password, archive checksum,
  DB dump readability, and extracted file count BEFORE touching live media or
  the live database. The media swap has automatic rollback if DB restore fails.
- Provider tokens and local state live in `cloud_backup_dir` (mode 0700/0600).
"""

from __future__ import annotations

import asyncio
import configparser
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

import httpx
from fastapi import HTTPException
from sqlalchemy import func, select, text

from app.config import BASE_DIR, get_settings
from app.core import backup_crypto, env_file, storage_migration
from app.core.storage import get_storage
from app.db.base import async_session_maker, engine
from app.db.models import Asset, Job, JobStatusEnum, TripoDelivery

logger = logging.getLogger(__name__)

PROVIDERS: tuple[str, ...] = ("onedrive", "gdrive")
PROVIDER_TYPES: dict[str, str] = {"onedrive": "onedrive", "gdrive": "drive"}
MAX_KEEP = 2
MIN_KEEP = 1
_FREE_SPACE_MARGIN = 512 * 1024 * 1024  # 512 MiB
_LOW_CLOUD_MARGIN = 512 * 1024 * 1024  # 512 MiB
_ARCHIVE_RE = re.compile(r"^comfy-backup-(\d{8}-\d{6})\.tar\.(zst|gz)\.enc$")
_FOLDER_RE = re.compile(r"^[A-Za-z0-9._ -]{1,100}$")
_VERSION_RE = re.compile(r"rclone\s+v?(\d+)\.(\d+)(?:\.(\d+))?")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_ACTIVE_JOB_STATUSES = (
    JobStatusEnum.pending,
    JobStatusEnum.waiting_for_backend,
    JobStatusEnum.running,
)

_PRESERVED_ENV_KEYS = frozenset(
    {
        "DATABASE_URL",
        "MEDIA_DIR",
        "FRONTEND_DIST_DIR",
        "CACHE_DIR",
        "LOG_DIR",
        "AGENT_RUNNER_URL",
        "AGENT_MCP_URL",
        "RCLONE_PATH",
    }
)

OpStatus = Literal[
    "idle",
    "preparing",
    "archiving",
    "uploading",
    "pruning",
    "downloading",
    "verifying",
    "applying",
    "restarting",
    "done",
    "error",
]

ACTIVE_STATUSES: frozenset[str] = frozenset(
    {"preparing", "archiving", "uploading", "pruning", "downloading", "verifying", "applying", "restarting"}
)


@dataclass
class _OperationState:
    status: OpStatus = "idle"
    kind: Literal["backup", "restore"] | None = None
    trigger: Literal["manual", "scheduled"] | None = None
    provider: str | None = None
    progress_pct: float = 0.0
    bytes_done: int = 0
    bytes_total: int = 0
    speed_bps: float = 0.0
    eta_seconds: float | None = None
    detail: str = ""
    error: str | None = None
    cancellable: bool = False
    started_at: float | None = None
    finished_at: float | None = None
    results: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "kind": self.kind,
            "trigger": self.trigger,
            "provider": self.provider,
            "progress_pct": round(self.progress_pct, 1),
            "bytes_done": int(self.bytes_done),
            "bytes_total": int(self.bytes_total),
            "speed_bps": round(self.speed_bps, 1),
            "eta_seconds": None if self.eta_seconds is None else round(self.eta_seconds, 1),
            "detail": self.detail,
            "error": self.error,
            "cancellable": self.cancellable,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "results": dict(self.results),
        }


_state = _OperationState()
_cancel_event = threading.Event()
_active_proc_lock = threading.Lock()
_active_procs: list[subprocess.Popen[Any]] = []
_rclone_version_cache: tuple[str, str, tuple[int, int, int]] | None = None
_provider_cache: dict[str, dict[str, Any]] = {}


def is_active() -> bool:
    return _state.status in ACTIVE_STATUSES


def _register_proc(proc: subprocess.Popen[Any]) -> None:
    with _active_proc_lock:
        _active_procs.append(proc)


def _unregister_proc(proc: subprocess.Popen[Any]) -> None:
    with _active_proc_lock:
        try:
            _active_procs.remove(proc)
        except ValueError:
            pass


def _terminate_active_procs() -> None:
    with _active_proc_lock:
        procs = list(_active_procs)
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass


def cancel_operation() -> dict[str, Any]:
    if not is_active():
        return _state.to_dict()
    if not _state.cancellable:
        raise HTTPException(409, "Current phase cannot be cancelled safely")
    _cancel_event.set()
    _state.detail = "Cancelling..."
    _terminate_active_procs()
    return _state.to_dict()


# ---------- Tool discovery & paths ----------


def find_rclone() -> str | None:
    s = get_settings()
    candidates: list[str] = []
    if s.rclone_path:
        candidates.append(s.rclone_path)
    candidates.extend(["/usr/local/bin/rclone", "/usr/bin/rclone"])
    which = shutil.which("rclone")
    if which:
        candidates.append(which)
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _get_rclone_info() -> tuple[str | None, str | None, tuple[int, int, int] | None]:
    global _rclone_version_cache
    path = find_rclone()
    if not path:
        _rclone_version_cache = None
        return None, None, None
    if _rclone_version_cache and _rclone_version_cache[0] == path:
        return _rclone_version_cache[0], _rclone_version_cache[1], _rclone_version_cache[2]
    try:
        res = subprocess.run([path, "version"], capture_output=True, text=True, timeout=10, check=False)
        first_line = (res.stdout or res.stderr or "").splitlines()[0] if (res.stdout or res.stderr) else ""
        m = _VERSION_RE.search(first_line)
        if m:
            ver_tuple = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
            ver_str = f"{ver_tuple[0]}.{ver_tuple[1]}.{ver_tuple[2]}"
        else:
            ver_tuple = (0, 0, 0)
            ver_str = first_line.strip() or "unknown"
        _rclone_version_cache = (path, ver_str, ver_tuple)
        return path, ver_str, ver_tuple
    except Exception:
        return path, None, None


def find_zstd() -> str | None:
    return shutil.which("zstd")


def _config_dir() -> Path:
    d = Path(get_settings().cloud_backup_dir)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _rclone_conf_path() -> Path:
    return _config_dir() / "rclone.conf"


def _state_path() -> Path:
    return _config_dir() / "state.json"


def _meta_cache_dir() -> Path:
    d = _config_dir() / "meta_cache"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def _resolve_work_dir() -> Path:
    s = get_settings()
    candidates: list[Path] = []
    if s.cloud_backup_work_dir:
        candidates.append(Path(s.cloud_backup_work_dir))
    media_parent = Path(s.media_dir).resolve().parent
    if media_parent.exists() and os.access(media_parent, os.W_OK):
        candidates.append(media_parent / ".cloud-backup-work")
    shared_media = Path("/home/keresh/media")
    if shared_media.exists() and os.access(shared_media, os.W_OK):
        candidates.append(shared_media / ".comfy-cloud-backup-work")
    candidates.append(Path(tempfile.gettempdir()) / "comfy-cloud-backup-work")

    media_root = Path(s.media_dir).resolve()
    for cand in candidates:
        resolved = cand.resolve()
        if resolved == media_root or _is_relative_to(resolved, media_root):
            continue
        try:
            cand.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.access(cand, os.W_OK):
                return cand
        except OSError:
            continue
    raise RuntimeError("No writable staging directory available for cloud backups")


def _is_relative_to(a: Path, b: Path) -> bool:
    try:
        a.relative_to(b)
        return True
    except ValueError:
        return False


def _atomic_write_json(path: Path, data: dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _load_local_state() -> dict[str, Any]:
    path = _state_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_local_state(data: dict[str, Any]) -> None:
    _atomic_write_json(_state_path(), data, mode=0o600)


# ---------- Config & schedule ----------


def _clamp_keep(value: int | None) -> int:
    raw = get_settings().cloud_backup_keep if value is None else value
    return max(MIN_KEEP, min(MAX_KEEP, int(raw)))


def _clamp_day(value: int | None) -> int:
    raw = get_settings().cloud_backup_schedule_day if value is None else value
    return max(0, min(6, int(raw)))


def _clamp_hour(value: int | None) -> int:
    raw = get_settings().cloud_backup_schedule_hour if value is None else value
    return max(0, min(23, int(raw)))


def _validate_folder(folder: str) -> str:
    clean = folder.strip().strip("/")
    if not clean:
        raise ValueError("Remote folder name cannot be empty")
    if ".." in clean or "/" in clean or "\\" in clean or not _FOLDER_RE.fullmatch(clean):
        raise ValueError("Remote folder name must be a single folder name (letters, digits, spaces, ., _, -)")
    return clean


def compute_next_run(day: int, hour: int, now: datetime | None = None) -> datetime:
    ref = now or datetime.now().astimezone()
    days_ahead = (day - ref.weekday()) % 7
    candidate = ref.replace(hour=hour, minute=0, second=0, microsecond=0) + timedelta(days=days_ahead)
    if candidate <= ref:
        candidate += timedelta(days=7)
    return candidate


def get_config() -> dict[str, Any]:
    s = get_settings()
    return {
        "enabled": bool(s.cloud_backup_enabled),
        "folder": s.cloud_backup_folder or "ComfyOrchestratorBackups",
        "keep": _clamp_keep(s.cloud_backup_keep),
        "schedule_day": _clamp_day(s.cloud_backup_schedule_day),
        "schedule_hour": _clamp_hour(s.cloud_backup_schedule_hour),
        "has_password": bool(s.cloud_backup_password),
    }


def update_config(
    *,
    enabled: bool | None = None,
    folder: str | None = None,
    keep: int | None = None,
    schedule_day: int | None = None,
    schedule_hour: int | None = None,
    password: str | None = None,
    clear_password: bool = False,
) -> dict[str, Any]:
    updates: dict[str, str] = {}
    schedule_changed = False
    was_enabled = bool(get_settings().cloud_backup_enabled)

    if enabled is not None:
        updates["CLOUD_BACKUP_ENABLED"] = "true" if enabled else "false"
        if enabled != was_enabled:
            schedule_changed = True
    if folder is not None:
        updates["CLOUD_BACKUP_FOLDER"] = _validate_folder(folder)
    if keep is not None:
        updates["CLOUD_BACKUP_KEEP"] = str(_clamp_keep(keep))
    if schedule_day is not None:
        updates["CLOUD_BACKUP_SCHEDULE_DAY"] = str(_clamp_day(schedule_day))
        schedule_changed = True
    if schedule_hour is not None:
        updates["CLOUD_BACKUP_SCHEDULE_HOUR"] = str(_clamp_hour(schedule_hour))
        schedule_changed = True
    if clear_password:
        updates["CLOUD_BACKUP_PASSWORD"] = ""
    elif password is not None and password != "":
        if "\n" in password or "\r" in password:
            raise ValueError("Encryption password cannot contain newlines")
        updates["CLOUD_BACKUP_PASSWORD"] = password

    if updates:
        env_file.set_env_vars(updates, sync_environ=True)
        get_settings.cache_clear()

    if schedule_changed or enabled is not None:
        st = _load_local_state()
        cfg = get_config()
        if cfg["enabled"]:
            st["next_run_at"] = compute_next_run(cfg["schedule_day"], cfg["schedule_hour"]).isoformat()
        else:
            st.pop("next_run_at", None)
        _save_local_state(st)

    return get_config()


# ---------- rclone.conf & token parsing ----------


def _read_rclone_conf() -> configparser.RawConfigParser:
    cfg = configparser.RawConfigParser(interpolation=None)
    cfg.optionxform = str  # type: ignore[assignment]
    path = _rclone_conf_path()
    if path.is_file():
        cfg.read(path, encoding="utf-8")
    return cfg


def _write_rclone_conf(cfg: configparser.RawConfigParser) -> None:
    path = _rclone_conf_path()
    buf = io.StringIO()
    cfg.write(buf)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".rclone.conf.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(buf.getvalue())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _configured_providers() -> list[str]:
    cfg = _read_rclone_conf()
    return [p for p in PROVIDERS if cfg.has_section(p)]


def parse_rclone_token(raw: str) -> str:
    """Extract and validate an rclone OAuth JSON token from raw JSON or full
    `rclone authorize` stdout (including `---> ... <---` markers)."""
    text_in = _ANSI_RE.sub("", raw or "").strip()
    if not text_in:
        raise ValueError("Token text is empty")

    candidates: list[str] = []
    if "--->" in text_in and "<---" in text_in:
        between = text_in.split("--->", 1)[1].split("<---", 1)[0].strip()
        candidates.append(between)
    candidates.append(text_in)

    # Fallback: scan balanced JSON object containing "access_token"
    start = text_in.find("{")
    end = text_in.rfind("}")
    if start != -1 and end > start:
        candidates.append(text_in[start : end + 1])

    for cand in candidates:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("access_token"), str) and obj["access_token"].strip():
            return json.dumps(obj, separators=(",", ":"))

    raise ValueError("Could not find a valid OAuth token JSON containing access_token")


def _validate_provider(provider: str) -> str:
    if provider not in PROVIDERS:
        raise HTTPException(404, f"Unknown cloud provider: {provider}")
    return provider


def _remote_base(provider: str) -> str:
    folder = _validate_folder(get_settings().cloud_backup_folder or "ComfyOrchestratorBackups")
    return f"{provider}:{folder}"


async def _run_rclone(
    args: list[str],
    *,
    timeout: float = 60.0,
    on_stats: Any = None,
    cancellable: bool = False,
) -> tuple[int, str, str]:
    rclone = find_rclone()
    if not rclone:
        raise RuntimeError("rclone is not installed on this server")
    conf = _rclone_conf_path()
    cmd = [rclone, "--config", str(conf), *args]

    if on_stats is None and not cancellable:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"rclone timed out after {timeout:.0f}s")
        return proc.returncode or 0, out_b.decode("utf-8", errors="replace"), err_b.decode("utf-8", errors="replace")

    def _run_sync() -> tuple[int, str, str]:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        _register_proc(proc)
        stdout_lines: list[str] = []
        stderr_tail: list[str] = []

        def _drain_stdout() -> None:
            if proc.stdout is None:
                return
            for line in proc.stdout:
                stdout_lines.append(line)

        t_out = threading.Thread(target=_drain_stdout, daemon=True)
        t_out.start()

        try:
            if proc.stderr is not None:
                for line in proc.stderr:
                    if cancellable and _cancel_event.is_set():
                        _terminate_active_procs()
                        break
                    line_s = line.strip()
                    if not line_s:
                        continue
                    if on_stats is not None:
                        try:
                            payload = json.loads(line_s)
                        except json.JSONDecodeError:
                            stderr_tail.append(line_s)
                            if len(stderr_tail) > 40:
                                stderr_tail.pop(0)
                            continue
                        if isinstance(payload, dict):
                            if "stats" in payload and isinstance(payload["stats"], dict):
                                on_stats(payload["stats"])
                            elif payload.get("level") in ("error", "critical"):
                                stderr_tail.append(str(payload.get("msg") or line_s))
                                if len(stderr_tail) > 40:
                                    stderr_tail.pop(0)
                    else:
                        stderr_tail.append(line_s)
                        if len(stderr_tail) > 40:
                            stderr_tail.pop(0)
            rc = proc.wait(timeout=timeout if timeout > 0 else None)
        finally:
            _unregister_proc(proc)
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            t_out.join(timeout=2)

        return rc, "".join(stdout_lines), "\n".join(stderr_tail)

    return await asyncio.to_thread(_run_sync)


async def _fetch_onedrive_drive_info(access_token: str) -> tuple[str, str, str]:
    """Returns (drive_id, drive_type, account_label) from Microsoft Graph."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
        res = await client.get(
            "https://graph.microsoft.com/v1.0/me/drive",
            headers={"Authorization": f"Bearer {access_token}"},
        )
    if res.status_code == 401:
        raise ValueError("OneDrive token is invalid or expired (HTTP 401). Run `rclone authorize \"onedrive\"` again.")
    if res.status_code != 200:
        raise ValueError(f"Microsoft Graph /me/drive returned HTTP {res.status_code}: {res.text[:240]}")
    data = res.json()
    drive_id = str(data.get("id") or "").strip()
    drive_type = str(data.get("driveType") or "personal").strip()
    owner = data.get("owner") or {}
    user = owner.get("user") or {}
    account = str(user.get("email") or user.get("displayName") or drive_type).strip()
    if not drive_id:
        raise ValueError("Microsoft Graph did not return a OneDrive drive_id")
    return drive_id, drive_type, account


async def connect_provider(
    provider: str,
    token_text: str,
    client_id: str = "",
    client_secret: str = "",
) -> dict[str, Any]:
    _validate_provider(provider)
    if not find_rclone():
        raise HTTPException(400, "rclone is not installed on this server")

    normalized_token = parse_rclone_token(token_text)
    token_obj = json.loads(normalized_token)

    extra_section: dict[str, str] = {}
    account_label: str | None = None
    if provider == "onedrive":
        drive_id, drive_type, account_label = await _fetch_onedrive_drive_info(token_obj["access_token"])
        extra_section["drive_id"] = drive_id
        extra_section["drive_type"] = drive_type
    else:
        extra_section["scope"] = "drive"

    if client_id.strip():
        extra_section["client_id"] = client_id.strip()
    if client_secret.strip():
        extra_section["client_secret"] = client_secret.strip()

    cfg = _read_rclone_conf()
    previous: dict[str, str] | None = dict(cfg.items(provider)) if cfg.has_section(provider) else None
    cfg.remove_section(provider)
    cfg.add_section(provider)
    cfg.set(provider, "type", PROVIDER_TYPES[provider])
    cfg.set(provider, "token", normalized_token)
    for k, v in extra_section.items():
        cfg.set(provider, k, v)
    _write_rclone_conf(cfg)

    try:
        rc_about, out_about, err_about = await _run_rclone(["about", f"{provider}:", "--json"], timeout=30)
        if rc_about != 0:
            raise ValueError(f"Connection check failed: {(err_about or out_about).strip()[:300]}")
        rc_mk, out_mk, err_mk = await _run_rclone(["mkdir", _remote_base(provider)], timeout=30)
        if rc_mk != 0:
            raise ValueError(f"Failed to create remote backup folder: {(err_mk or out_mk).strip()[:300]}")
    except Exception:
        # Roll back to previous config section (or remove it) so a broken token never stays saved.
        rollback = _read_rclone_conf()
        rollback.remove_section(provider)
        if previous is not None:
            rollback.add_section(provider)
            for k, v in previous.items():
                rollback.set(provider, k, v)
        _write_rclone_conf(rollback)
        raise

    st = _load_local_state()
    accounts = dict(st.get("accounts") or {})
    if account_label:
        accounts[provider] = account_label
    st["accounts"] = accounts
    _save_local_state(st)

    await refresh_providers([provider])
    return get_overview()


def disconnect_provider(provider: str) -> dict[str, Any]:
    _validate_provider(provider)
    cfg = _read_rclone_conf()
    if cfg.has_section(provider):
        cfg.remove_section(provider)
        _write_rclone_conf(cfg)
    _provider_cache.pop(provider, None)
    st = _load_local_state()
    accounts = dict(st.get("accounts") or {})
    accounts.pop(provider, None)
    st["accounts"] = accounts
    _save_local_state(st)
    cache_dir = _meta_cache_dir() / provider
    if cache_dir.exists():
        shutil.rmtree(cache_dir, ignore_errors=True)
    return get_overview()


# ---------- Remote inspection & metadata cache ----------


def _parse_archive_timestamp(filename: str) -> str | None:
    m = _ARCHIVE_RE.fullmatch(filename)
    if not m:
        return None
    return m.group(1)


def _sidecar_name(archive_filename: str) -> str:
    return f"{archive_filename}.meta.json"


async def _get_remote_quota(provider: str) -> dict[str, Any] | None:
    rc, out, _err = await _run_rclone(["about", f"{provider}:", "--json"], timeout=25)
    if rc != 0:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return {
        "total": data.get("total"),
        "used": data.get("used"),
        "free": data.get("free"),
    }


async def _list_remote_files(provider: str) -> list[dict[str, Any]]:
    remote = _remote_base(provider)
    rc, out, err = await _run_rclone(["lsjson", remote, "--files-only"], timeout=30)
    if rc != 0:
        lower = (err or "").lower()
        if "directory not found" in lower or "not found" in lower or "does not exist" in lower:
            return []
        raise RuntimeError(f"rclone lsjson failed for {provider}: {(err or out).strip()[:240]}")
    try:
        items = json.loads(out)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid lsjson output from rclone for {provider}: {exc}") from exc
    return items if isinstance(items, list) else []


async def _fetch_sidecar(provider: str, archive_filename: str, remote_sidecar_exists: bool) -> dict[str, Any] | None:
    cache_file = _meta_cache_dir() / provider / _sidecar_name(archive_filename)
    if cache_file.is_file():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    if not remote_sidecar_exists:
        return None
    cache_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    remote_path = f"{_remote_base(provider)}/{_sidecar_name(archive_filename)}"
    rc, _out, _err = await _run_rclone(["copyto", remote_path, str(cache_file)], timeout=25)
    if rc != 0 or not cache_file.is_file():
        return None
    try:
        os.chmod(cache_file, 0o600)
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        cache_file.unlink(missing_ok=True)
        return None


async def refresh_providers(only: list[str] | None = None) -> dict[str, Any]:
    configured = _configured_providers()
    targets = [p for p in (only or list(PROVIDERS)) if p in configured]
    for p in PROVIDERS:
        if p not in configured:
            _provider_cache.pop(p, None)

    if not find_rclone():
        return get_overview()

    for provider in targets:
        entry: dict[str, Any] = {
            "quota": None,
            "backups": [],
            "error": None,
            "refreshed_at": time.time(),
        }
        try:
            quota = await _get_remote_quota(provider)
            entry["quota"] = quota
            files = await _list_remote_files(provider)
            names = {str(f.get("Name") or "") for f in files if isinstance(f, dict)}
            backups: list[dict[str, Any]] = []
            for f in files:
                if not isinstance(f, dict):
                    continue
                name = str(f.get("Name") or "")
                m = _ARCHIVE_RE.fullmatch(name)
                if not m:
                    continue
                stamp, comp = m.group(1), m.group(2)
                sidecar = await _fetch_sidecar(provider, name, _sidecar_name(name) in names)
                size_bytes = int(f.get("Size") or 0)
                created_at = (sidecar or {}).get("created_at") or f.get("ModTime")
                backups.append(
                    {
                        "filename": name,
                        "id": stamp,
                        "created_at": created_at,
                        "archive_bytes": int((sidecar or {}).get("archive_bytes") or size_bytes),
                        "media_bytes": (sidecar or {}).get("media_bytes"),
                        "asset_count": (sidecar or {}).get("asset_count"),
                        "media_file_count": (sidecar or {}).get("media_file_count"),
                        "db_tables": (sidecar or {}).get("db_tables"),
                        "compression": (sidecar or {}).get("compression") or comp,
                        "encrypted": True,
                        "sha256": (sidecar or {}).get("archive_sha256"),
                    }
                )
            backups.sort(key=lambda b: b["id"], reverse=True)
            entry["backups"] = backups
        except Exception as exc:
            entry["error"] = str(exc)
        _provider_cache[provider] = entry

    return get_overview()


def get_overview() -> dict[str, Any]:
    rclone_path, rclone_version, ver_tuple = _get_rclone_info()
    zstd_path = find_zstd()
    configured = _configured_providers()
    st = _load_local_state()
    accounts = st.get("accounts") if isinstance(st.get("accounts"), dict) else {}

    providers_out: dict[str, dict[str, Any]] = {}
    for p in PROVIDERS:
        connected = p in configured
        cached = _provider_cache.get(p) or {}
        providers_out[p] = {
            "id": p,
            "connected": connected,
            "account": accounts.get(p),
            "quota": cached.get("quota") if connected else None,
            "backups": list(cached.get("backups") or []) if connected else [],
            "error": cached.get("error") if connected else None,
            "refreshed_at": cached.get("refreshed_at") if connected else None,
        }

    return {
        "rclone_available": bool(rclone_path),
        "rclone_version": rclone_version,
        "rclone_modern": bool(ver_tuple and ver_tuple >= (1, 66, 0)),
        "zstd_available": bool(zstd_path),
        "config": get_config(),
        "next_run_at": st.get("next_run_at"),
        "last_backup": st.get("last_backup"),
        "last_restore": st.get("last_restore"),
        "providers": providers_out,
        "operation": _state.to_dict(),
    }


# ---------- Database helpers (Postgres + SQLite) ----------


def _parse_db_url() -> dict[str, Any]:
    url = get_settings().database_url
    clean = url
    for driver in ("+asyncpg", "+psycopg2", "+psycopg", "+aiosqlite"):
        clean = clean.replace(driver, "")
    u = urlparse(clean)
    if clean.startswith("postgres"):
        return {
            "kind": "postgres",
            "host": u.hostname or "localhost",
            "port": str(u.port or 5432),
            "user": unquote(u.username or ""),
            "password": unquote(u.password or ""),
            "database": (u.path or "").lstrip("/"),
        }
    if clean.startswith("sqlite"):
        raw_path = unquote(u.path or "")
        return {
            "kind": "sqlite",
            "path": raw_path,
        }
    raise RuntimeError(f"Unsupported database URL scheme for cloud backup: {u.scheme}")


def _pg_env(db_info: dict[str, Any]) -> dict[str, str]:
    env = dict(os.environ)
    env["PGHOST"] = db_info["host"]
    env["PGPORT"] = db_info["port"]
    env["PGUSER"] = db_info["user"]
    env["PGDATABASE"] = db_info["database"]
    if db_info.get("password"):
        env["PGPASSWORD"] = db_info["password"]
    return env


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(4 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _dump_database(stage_dir: Path) -> tuple[str, str, int | None]:
    """Dump DB into `stage_dir`. Returns (filename, sha256_hex, table_count)."""
    db_info = _parse_db_url()
    if db_info["kind"] == "postgres":
        env = _pg_env(db_info)
        dump_part = stage_dir / "db.dump.part"
        dump_file = stage_dir / "db.dump"
        res = subprocess.run(
            ["pg_dump", "-Fc", "-f", str(dump_part)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"pg_dump failed: {(res.stderr or res.stdout).strip()[:400]}")
        os.replace(dump_part, dump_file)

        verify = subprocess.run(
            ["pg_restore", "--list", str(dump_file)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if verify.returncode != 0:
            raise RuntimeError(f"pg_restore --list verification failed: {(verify.stderr or '').strip()[:300]}")
        (stage_dir / "db.contents.txt").write_text(verify.stdout, encoding="utf-8")
        tables = sum(1 for line in verify.stdout.splitlines() if "TABLE DATA" in line)
        return "db.dump", _sha256_file(dump_file), tables

    # SQLite fallback (dev / tests)
    src_path = Path(db_info["path"])
    if not src_path.is_file():
        raise RuntimeError(f"SQLite database file not found: {src_path}")
    dst_path = stage_dir / "db.sqlite"
    src_conn = sqlite3.connect(str(src_path))
    dst_conn = sqlite3.connect(str(dst_path))
    try:
        src_conn.backup(dst_conn)
        check = dst_conn.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError(f"SQLite backup integrity_check failed: {check}")
        tables = dst_conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
    finally:
        dst_conn.close()
        src_conn.close()
    return "db.sqlite", _sha256_file(dst_path), int(tables)


def _verify_db_dump(extracted_dir: Path, db_info: dict[str, Any], manifest: dict[str, Any]) -> Path:
    expected_sha = manifest.get("db_sha256")
    if db_info["kind"] == "postgres":
        dump_path = extracted_dir / "db.dump"
        if not dump_path.is_file():
            raise RuntimeError("Backup archive does not contain db.dump for PostgreSQL")
        if expected_sha and _sha256_file(dump_path) != expected_sha:
            raise RuntimeError("db.dump SHA-256 mismatch")
        verify = subprocess.run(
            ["pg_restore", "--list", str(dump_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if verify.returncode != 0:
            raise RuntimeError(f"db.dump failed pg_restore --list: {(verify.stderr or '').strip()[:300]}")
        return dump_path

    dump_path = extracted_dir / "db.sqlite"
    if not dump_path.is_file():
        raise RuntimeError("Backup archive does not contain db.sqlite for SQLite")
    if expected_sha and _sha256_file(dump_path) != expected_sha:
        raise RuntimeError("db.sqlite SHA-256 mismatch")
    conn = sqlite3.connect(str(dump_path))
    try:
        check = conn.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError(f"db.sqlite integrity_check failed: {check}")
    finally:
        conn.close()
    return dump_path


def _restore_database(dump_path: Path, db_info: dict[str, Any]) -> None:
    if db_info["kind"] == "postgres":
        env = _pg_env(db_info)
        # Terminate any lingering connections to the target DB so --clean can drop objects cleanly.
        subprocess.run(
            [
                "psql",
                "-v",
                "ON_ERROR_STOP=0",
                "-c",
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid();",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        res = subprocess.run(
            ["pg_restore", "--clean", "--if-exists", "--no-owner", "--no-privileges", "-d", db_info["database"], str(dump_path)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"pg_restore failed (code {res.returncode}): {(res.stderr or res.stdout).strip()[:500]}")

        mig = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            check=False,
        )
        if mig.returncode != 0:
            raise RuntimeError(f"alembic upgrade head failed: {(mig.stderr or mig.stdout).strip()[:500]}")
        return

    # SQLite restore
    target = Path(db_info["path"])
    for suffix in ("-wal", "-shm"):
        side = Path(f"{target}{suffix}")
        side.unlink(missing_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(dump_path, target)


async def _query_db_meta() -> tuple[int, str | None]:
    async with async_session_maker() as db:
        asset_count = int((await db.execute(select(func.count()).select_from(Asset))).scalar_one())
        rev: str | None = None
        try:
            row = (await db.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))).first()
            if row:
                rev = str(row[0])
        except Exception:
            pass
    return asset_count, rev


# ---------- Streaming archive + encrypt / decrypt + extract ----------


def _archive_and_encrypt(
    stage_dir: Path,
    entries: list[str],
    archive_path: Path,
    password: str,
    use_zstd: bool,
    approx_total_bytes: int,
) -> tuple[int, int, str]:
    """Stream tar -> compressor -> AES-256-GCM encryption into `archive_path`."""
    tar_cmd = ["tar", "-chf", "-", "-C", str(stage_dir), *entries]
    comp_cmd = ["zstd", "-T2", "-3", "-c"] if use_zstd else ["gzip", "-1", "-c"]

    tar_proc = subprocess.Popen(
        tar_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _register_proc(tar_proc)
    comp_proc = subprocess.Popen(
        comp_cmd,
        stdin=tar_proc.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _register_proc(comp_proc)
    if tar_proc.stdout is not None:
        tar_proc.stdout.close()  # Let comp_proc own the pipe reader end.

    tar_err_buf: list[bytes] = []
    comp_err_buf: list[bytes] = []

    def _drain(stream: Any, buf: list[bytes]) -> None:
        if stream is None:
            return
        try:
            data = stream.read()
            if data:
                buf.append(data)
        except Exception:
            pass

    t_tar_err = threading.Thread(target=_drain, args=(tar_proc.stderr, tar_err_buf), daemon=True)
    t_comp_err = threading.Thread(target=_drain, args=(comp_proc.stderr, comp_err_buf), daemon=True)
    t_tar_err.start()
    t_comp_err.start()

    start_ts = time.monotonic()

    def _on_progress(pt_done: int, enc_done: int) -> None:
        elapsed = max(0.001, time.monotonic() - start_ts)
        _state.bytes_done = enc_done
        _state.bytes_total = max(approx_total_bytes, enc_done)
        _state.speed_bps = enc_done / elapsed
        if approx_total_bytes > 0:
            # Compressed output is typically smaller than raw media; cap at 99% until finalized.
            ratio = min(0.99, pt_done / approx_total_bytes)
            _state.progress_pct = round(ratio * 100.0, 1)

    try:
        assert comp_proc.stdout is not None
        pt_bytes, enc_bytes, sha_hex = backup_crypto.encrypt_stream(
            comp_proc.stdout,
            archive_path,
            password,
            on_progress=_on_progress,
            cancel_check=_cancel_event.is_set,
        )
    except BaseException:
        for p in (comp_proc, tar_proc):
            if p.poll() is None:
                p.kill()
        raise
    finally:
        if comp_proc.stdout is not None:
            comp_proc.stdout.close()
        tar_rc = tar_proc.wait()
        comp_rc = comp_proc.wait()
        _unregister_proc(comp_proc)
        _unregister_proc(tar_proc)
        t_tar_err.join(timeout=2)
        t_comp_err.join(timeout=2)

    if _cancel_event.is_set():
        raise InterruptedError("Backup cancelled")
    if tar_rc != 0:
        err = b"".join(tar_err_buf).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"tar failed (code {tar_rc}): {err[:400]}")
    if comp_rc != 0:
        err = b"".join(comp_err_buf).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"compressor failed (code {comp_rc}): {err[:400]}")

    return pt_bytes, enc_bytes, sha_hex


def _decrypt_and_extract(
    archive_path: Path,
    extracted_dir: Path,
    password: str,
    comp: str,
) -> None:
    """Stream decrypt -> decompress -> tar extract into `extracted_dir`."""
    extracted_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if comp == "zst":
        if not find_zstd():
            raise RuntimeError("zstd is required to decompress this backup archive")
        decomp_cmd = ["zstd", "-d", "-c"]
    else:
        decomp_cmd = ["gzip", "-d", "-c"]
    tar_cmd = ["tar", "-xf", "-", "--no-same-owner", "--no-same-permissions", "-C", str(extracted_dir)]

    decomp_proc = subprocess.Popen(
        decomp_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _register_proc(decomp_proc)
    tar_proc = subprocess.Popen(
        tar_cmd,
        stdin=decomp_proc.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _register_proc(tar_proc)
    if decomp_proc.stdout is not None:
        decomp_proc.stdout.close()

    decomp_err_buf: list[bytes] = []
    tar_err_buf: list[bytes] = []

    def _drain(stream: Any, buf: list[bytes]) -> None:
        if stream is None:
            return
        try:
            data = stream.read()
            if data:
                buf.append(data)
        except Exception:
            pass

    t_decomp_err = threading.Thread(target=_drain, args=(decomp_proc.stderr, decomp_err_buf), daemon=True)
    t_tar_err = threading.Thread(target=_drain, args=(tar_proc.stderr, tar_err_buf), daemon=True)
    t_decomp_err.start()
    t_tar_err.start()

    total_enc = archive_path.stat().st_size
    start_ts = time.monotonic()

    def _on_progress(enc_read: int, _pt_written: int) -> None:
        elapsed = max(0.001, time.monotonic() - start_ts)
        _state.bytes_done = enc_read
        _state.bytes_total = total_enc
        _state.speed_bps = enc_read / elapsed
        _state.progress_pct = round(min(99.0, (enc_read / max(1, total_enc)) * 100.0), 1)

    try:
        assert decomp_proc.stdin is not None
        backup_crypto.decrypt_stream(
            archive_path,
            decomp_proc.stdin,
            password,
            on_progress=_on_progress,
            cancel_check=_cancel_event.is_set,
        )
    except BaseException:
        for p in (decomp_proc, tar_proc):
            if p.poll() is None:
                p.kill()
        raise
    finally:
        if decomp_proc.stdin is not None:
            try:
                decomp_proc.stdin.close()
            except OSError:
                pass
        decomp_rc = decomp_proc.wait()
        tar_rc = tar_proc.wait()
        _unregister_proc(decomp_proc)
        _unregister_proc(tar_proc)
        t_decomp_err.join(timeout=2)
        t_tar_err.join(timeout=2)

    if _cancel_event.is_set():
        raise InterruptedError("Restore cancelled")
    if decomp_rc != 0:
        err = b"".join(decomp_err_buf).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Decompression failed (code {decomp_rc}): {err[:400]}")
    if tar_rc != 0:
        err = b"".join(tar_err_buf).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"tar extract failed (code {tar_rc}): {err[:400]}")

    # Safety check: reject any symlink pointing outside extracted_dir.
    root_resolved = extracted_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(extracted_dir, followlinks=False):
        for name in (*dirnames, *filenames):
            p = Path(dirpath) / name
            if p.is_symlink():
                target = p.resolve(strict=False)
                if not _is_relative_to(target, root_resolved):
                    raise RuntimeError(f"Unsafe symlink in backup archive: {p.relative_to(extracted_dir)}")


# ---------- Upload / prune helpers ----------


def _rclone_transfer_flags(provider: str) -> list[str]:
    flags = [
        "--stats",
        "1s",
        "--use-json-log",
        "--retries",
        "5",
        "--low-level-retries",
        "10",
    ]
    if provider == "onedrive":
        flags.extend(["--onedrive-chunk-size", "10M"])
    elif provider == "gdrive":
        flags.extend(["--drive-chunk-size", "64M"])
    return flags


def _make_stats_updater(fallback_total: int) -> Any:
    def _update(stats: dict[str, Any]) -> None:
        done = int(stats.get("bytes") or 0)
        total = int(stats.get("totalBytes") or fallback_total or 0)
        speed = float(stats.get("speed") or 0.0)
        eta = stats.get("eta")
        _state.bytes_done = done
        _state.bytes_total = total
        _state.speed_bps = speed
        _state.eta_seconds = float(eta) if isinstance(eta, (int, float)) else None
        if total > 0:
            _state.progress_pct = round(min(99.9, (done / total) * 100.0), 1)

    return _update


async def _prune_provider(provider: str, keep: int) -> list[str]:
    """Delete oldest backup archives (and sidecars) so at most `keep` remain."""
    remote = _remote_base(provider)
    files = await _list_remote_files(provider)
    names = {str(f.get("Name") or "") for f in files if isinstance(f, dict)}
    archives = sorted(
        (n for n in names if _ARCHIVE_RE.fullmatch(n)),
        key=lambda n: _parse_archive_timestamp(n) or "",
        reverse=True,
    )
    to_delete = archives[keep:]
    deleted: list[str] = []
    for name in to_delete:
        rc, _out, err = await _run_rclone(["deletefile", f"{remote}/{name}"], timeout=60)
        if rc != 0:
            raise RuntimeError(f"Failed to prune {name} on {provider}: {err.strip()[:200]}")
        sidecar = _sidecar_name(name)
        if sidecar in names:
            await _run_rclone(["deletefile", f"{remote}/{sidecar}"], timeout=30)
        cached = _meta_cache_dir() / provider / sidecar
        cached.unlink(missing_ok=True)
        deleted.append(name)
    return deleted


# ---------- Backup orchestration ----------


async def start_backup(
    *,
    providers: list[str] | None = None,
    trigger: Literal["manual", "scheduled"] = "manual",
) -> dict[str, Any]:
    if is_active():
        raise HTTPException(409, "A cloud backup or restore is already running")
    if storage_migration.get_status().get("status") in ("copying", "verifying"):
        raise HTTPException(409, "Storage migration is currently running")
    if not find_rclone():
        raise HTTPException(400, "rclone is not installed on this server")
    if not get_settings().cloud_backup_password:
        raise HTTPException(400, "Set an encryption password before creating a cloud backup")

    configured = _configured_providers()
    if providers:
        targets = [p for p in providers if p in configured]
    else:
        targets = list(configured)
    if not targets:
        raise HTTPException(400, "No cloud provider is connected (connect OneDrive and/or Google Drive first)")

    _cancel_event.clear()
    _state.status = "preparing"
    _state.kind = "backup"
    _state.trigger = trigger
    _state.provider = None
    _state.progress_pct = 0.0
    _state.bytes_done = 0
    _state.bytes_total = 0
    _state.speed_bps = 0.0
    _state.eta_seconds = None
    _state.detail = "Preparing database dump and manifest"
    _state.error = None
    _state.cancellable = True
    _state.started_at = time.time()
    _state.finished_at = None
    _state.results = {}

    from app.core import proxmox_power

    await proxmox_power.power_manager.on_new_node_job("cloud_backup", is_agent=False)
    asyncio.create_task(_run_backup(targets, trigger))
    return get_overview()


async def _run_backup(target_providers: list[str], trigger: Literal["manual", "scheduled"]) -> None:
    s = get_settings()
    password = s.cloud_backup_password
    keep = _clamp_keep(s.cloud_backup_keep)
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    use_zstd = find_zstd() is not None
    comp_ext = "zst" if use_zstd else "gz"
    archive_name = f"comfy-backup-{stamp}.tar.{comp_ext}.enc"
    sidecar_name = _sidecar_name(archive_name)

    work_parent: Path | None = None
    job_dir: Path | None = None
    provider_results: dict[str, dict[str, Any]] = {}
    any_ok = False

    try:
        work_parent = _resolve_work_dir()
        media_stats = await asyncio.to_thread(storage_migration.media_dir_stats)
        media_bytes = int(media_stats["size_bytes"])
        media_files = int(media_stats["file_count"])

        free_local = shutil.disk_usage(work_parent).free
        needed_local = int(media_bytes * 1.05) + _FREE_SPACE_MARGIN
        if free_local < needed_local:
            raise RuntimeError(
                f"Not enough free space in {work_parent}: {free_local} bytes free, need at least {needed_local}"
            )

        job_dir = work_parent / f"backup-{stamp}"
        stage_dir = job_dir / "stage"
        stage_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        # 1. Database dump
        db_filename, db_sha256, db_tables = await asyncio.to_thread(_dump_database, stage_dir)
        if _cancel_event.is_set():
            raise InterruptedError("Backup cancelled")

        # 2. .env copy
        env_src = BASE_DIR / ".env"
        has_env = False
        env_sha256: str | None = None
        if env_src.is_file():
            env_dst = stage_dir / "env"
            shutil.copy2(env_src, env_dst)
            os.chmod(env_dst, 0o600)
            env_sha256 = await asyncio.to_thread(_sha256_file, env_dst)
            has_env = True

        # 3. Manifest
        asset_count, alembic_rev = await _query_db_meta()
        db_info = _parse_db_url()
        manifest: dict[str, Any] = {
            "version": 1,
            "id": stamp,
            "created_at": datetime.now().astimezone().isoformat(),
            "db_kind": db_info["kind"],
            "db_filename": db_filename,
            "db_sha256": db_sha256,
            "db_tables": db_tables,
            "alembic_revision": alembic_rev,
            "asset_count": asset_count,
            "media_file_count": media_files,
            "media_bytes": media_bytes,
            "has_env": has_env,
            "env_sha256": env_sha256,
            "compression": comp_ext,
            "encrypted": True,
        }
        _atomic_write_json(stage_dir / "manifest.json", manifest, mode=0o600)

        entries = [db_filename, "manifest.json"]
        if (stage_dir / "db.contents.txt").is_file():
            entries.append("db.contents.txt")
        if has_env:
            entries.append("env")
        media_root = Path(s.media_dir).resolve()
        if media_root.exists():
            os.symlink(media_root, stage_dir / "media")
            entries.append("media")

        # 4. Stream tar -> zstd/gzip -> AES-256-GCM
        _state.status = "archiving"
        _state.detail = f"Compressing ({comp_ext}) and encrypting"
        _state.bytes_done = 0
        _state.bytes_total = media_bytes
        _state.progress_pct = 0.0

        archive_path = job_dir / archive_name
        pt_bytes, archive_bytes, archive_sha256 = await asyncio.to_thread(
            _archive_and_encrypt,
            stage_dir,
            entries,
            archive_path,
            password,
            use_zstd,
            media_bytes,
        )
        os.chmod(archive_path, 0o600)

        sidecar = {
            **manifest,
            "archive_filename": archive_name,
            "plaintext_bytes": pt_bytes,
            "archive_bytes": archive_bytes,
            "archive_sha256": archive_sha256,
        }
        sidecar_path = job_dir / sidecar_name
        _atomic_write_json(sidecar_path, sidecar, mode=0o600)

        # 5. Upload & enforce retention on EACH target provider
        for provider in target_providers:
            if _cancel_event.is_set():
                raise InterruptedError("Backup cancelled")

            _state.status = "uploading"
            _state.provider = provider
            _state.bytes_done = 0
            _state.bytes_total = archive_bytes
            _state.progress_pct = 0.0
            _state.speed_bps = 0.0
            _state.eta_seconds = None
            _state.detail = f"Uploading to {provider}"
            _state.cancellable = True

            try:
                remote = _remote_base(provider)
                rc_mk, out_mk, err_mk = await _run_rclone(["mkdir", remote], timeout=30)
                if rc_mk != 0:
                    raise RuntimeError(f"rclone mkdir failed: {(err_mk or out_mk).strip()[:240]}")

                # Pre-upload prune only if cloud free space is tight AND we'd still keep >= 1 backup.
                quota = await _get_remote_quota(provider)
                if quota and isinstance(quota.get("free"), (int, float)):
                    if quota["free"] < archive_bytes + _LOW_CLOUD_MARGIN and keep >= 2:
                        existing = await _list_remote_files(provider)
                        existing_archives = [
                            f for f in existing if isinstance(f, dict) and _ARCHIVE_RE.fullmatch(str(f.get("Name") or ""))
                        ]
                        if len(existing_archives) >= keep:
                            _state.status = "pruning"
                            _state.detail = f"Freeing space on {provider}"
                            await _prune_provider(provider, keep - 1)
                            _state.status = "uploading"
                            _state.detail = f"Uploading to {provider}"

                flags = _rclone_transfer_flags(provider)
                rc_up, out_up, err_up = await _run_rclone(
                    ["copyto", str(archive_path), f"{remote}/{archive_name}", *flags],
                    timeout=0,
                    on_stats=_make_stats_updater(archive_bytes),
                    cancellable=True,
                )
                if _cancel_event.is_set():
                    raise InterruptedError("Backup cancelled")
                if rc_up != 0:
                    raise RuntimeError(f"Upload failed: {(err_up or out_up).strip()[:300]}")

                rc_meta, _out_m, err_m = await _run_rclone(
                    ["copyto", str(sidecar_path), f"{remote}/{sidecar_name}"],
                    timeout=60,
                )
                if rc_meta != 0:
                    logger.warning("Failed to upload metadata sidecar to %s: %s", provider, err_m.strip()[:200])

                # Verify uploaded size matches local archive_bytes.
                rc_ls, out_ls, err_ls = await _run_rclone(
                    ["lsjson", f"{remote}/{archive_name}"],
                    timeout=30,
                )
                if rc_ls != 0:
                    raise RuntimeError(f"Upload verification failed: {err_ls.strip()[:200]}")
                ls_items = json.loads(out_ls)
                if not ls_items or int(ls_items[0].get("Size") or -1) != archive_bytes:
                    raise RuntimeError(f"Uploaded file size mismatch on {provider}")

                # Enforce strict retention (max `keep`, <= 2)
                _state.status = "pruning"
                _state.cancellable = False
                _state.detail = f"Pruning old backups on {provider}"
                deleted = await _prune_provider(provider, keep)

                # Prime local metadata cache for this archive.
                cached_meta = _meta_cache_dir() / provider / sidecar_name
                _atomic_write_json(cached_meta, sidecar, mode=0o600)

                provider_results[provider] = {
                    "ok": True,
                    "filename": archive_name,
                    "archive_bytes": archive_bytes,
                    "pruned": deleted,
                }
                any_ok = True
            except InterruptedError:
                raise
            except Exception as exc:
                logger.exception("Cloud backup failed for provider %s", provider)
                provider_results[provider] = {"ok": False, "error": str(exc)}
            _state.results = dict(provider_results)

        await refresh_providers(target_providers)

        st = _load_local_state()
        st["last_backup"] = {
            "at": datetime.now().astimezone().isoformat(),
            "trigger": trigger,
            "filename": archive_name,
            "archive_bytes": archive_bytes,
            "media_bytes": media_bytes,
            "ok": any_ok,
            "results": provider_results,
        }
        _save_local_state(st)

        _state.finished_at = time.time()
        _state.cancellable = False
        _state.provider = None
        _state.speed_bps = 0.0
        _state.eta_seconds = None
        if any_ok:
            _state.status = "done"
            _state.progress_pct = 100.0
            failed = [p for p, r in provider_results.items() if not r.get("ok")]
            _state.detail = f"Backup completed ({', '.join(failed)} failed)" if failed else "Backup completed"
            _state.error = None if not failed else "; ".join(f"{p}: {provider_results[p].get('error')}" for p in failed)
        else:
            _state.status = "error"
            _state.error = "; ".join(f"{p}: {r.get('error')}" for p, r in provider_results.items())
            _state.detail = "Backup failed on all providers"

    except InterruptedError:
        _state.status = "error"
        _state.error = "Cancelled"
        _state.detail = "Cancelled"
        _state.cancellable = False
        _state.finished_at = time.time()
    except Exception as exc:
        logger.exception("Cloud backup failed")
        _state.status = "error"
        _state.error = str(exc)
        _state.detail = "Backup failed"
        _state.cancellable = False
        _state.finished_at = time.time()
    finally:
        if job_dir and job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)


# ---------- 1-Click Restore orchestration ----------


async def _has_active_generation_jobs() -> int:
    async with async_session_maker() as db:
        jobs = int(
            (await db.execute(select(func.count()).select_from(Job).where(Job.status.in_(_ACTIVE_JOB_STATUSES)))).scalar_one()
        )
        from app.core.tripo_jobs import ACTIVE as TRIPO_ACTIVE_STATES

        tripo = int(
            (await db.execute(select(func.count()).select_from(TripoDelivery).where(TripoDelivery.state.in_(TRIPO_ACTIVE_STATES)))).scalar_one()
        )
    return jobs + tripo


def _merge_restored_env(restored_env_path: Path) -> None:
    """Copy raw restored env aside and merge keys while preserving local host/cloud settings."""
    env_raw_copy = BASE_DIR / ".env.restored-raw"
    shutil.copy2(restored_env_path, env_raw_copy)
    os.chmod(env_raw_copy, 0o600)

    restored_map = env_file.read_env_map(restored_env_path)
    updates: dict[str, str] = {}
    for k, v in restored_map.items():
        if k in _PRESERVED_ENV_KEYS or k.startswith("CLOUD_BACKUP_"):
            continue
        updates[k] = v
    if updates:
        env_file.set_env_vars(updates, sync_environ=True)
    get_settings.cache_clear()
    get_storage.cache_clear()


def _clear_cache_dir() -> None:
    cache_dir = Path(get_settings().cache_dir)
    if not cache_dir.is_dir():
        return
    for entry in cache_dir.iterdir():
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            pass


def _swap_media_in(extracted_media: Path, media_root: Path, restore_dir: Path, ts: str) -> tuple[Path | None, bool]:
    """Swap `extracted_media` into `media_root`. Returns (backup_path, moved_whole_dir)."""
    if not media_root.exists():
        media_root.mkdir(parents=True, exist_ok=True)

    parent_writable = os.access(media_root.parent, os.W_OK)
    same_device = False
    if parent_writable:
        try:
            same_device = os.stat(extracted_media).st_dev == os.stat(media_root.parent).st_dev
        except OSError:
            same_device = False

    if parent_writable and same_device:
        backup_dir = media_root.parent / f".media-pre-restore-{ts}"
        os.rename(media_root, backup_dir)
        try:
            os.rename(extracted_media, media_root)
        except BaseException:
            os.rename(backup_dir, media_root)
            raise
        return backup_dir, True

    # Fallback: move entries inside media_root to backup dir, then copy/move extracted entries in.
    backup_dir = restore_dir / "media_pre_restore"
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for child in list(media_root.iterdir()):
        shutil.move(str(child), str(backup_dir / child.name))
    try:
        for child in list(extracted_media.iterdir()):
            shutil.move(str(child), str(media_root / child.name))
    except BaseException:
        for child in list(media_root.iterdir()):
            shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink(missing_ok=True)
        for child in list(backup_dir.iterdir()):
            shutil.move(str(child), str(media_root / child.name))
        raise
    return backup_dir, False


def _rollback_media(media_root: Path, backup_dir: Path | None, moved_whole_dir: bool) -> None:
    if not backup_dir or not backup_dir.exists():
        return
    try:
        if moved_whole_dir:
            if media_root.exists():
                shutil.rmtree(media_root, ignore_errors=True)
            os.rename(backup_dir, media_root)
        else:
            if media_root.exists():
                for child in list(media_root.iterdir()):
                    shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink(missing_ok=True)
            for child in list(backup_dir.iterdir()):
                shutil.move(str(child), str(media_root / child.name))
    except Exception:
        logger.exception("Failed to roll back media_dir from %s", backup_dir)


async def start_restore(
    *,
    provider: str,
    filename: str,
    password: str | None = None,
) -> dict[str, Any]:
    _validate_provider(provider)
    if is_active():
        raise HTTPException(409, "A cloud backup or restore is already running")
    if storage_migration.get_status().get("status") in ("copying", "verifying"):
        raise HTTPException(409, "Storage migration is currently running")
    if provider not in _configured_providers():
        raise HTTPException(400, f"Cloud provider {provider} is not connected")
    if not _ARCHIVE_RE.fullmatch(filename):
        raise HTTPException(400, "Invalid backup archive filename")

    active_jobs = await _has_active_generation_jobs()
    if active_jobs > 0:
        raise HTTPException(409, f"Cannot restore while {active_jobs} generation job(s) are active")

    effective_pw = password if (password is not None and password != "") else get_settings().cloud_backup_password
    if not effective_pw:
        raise HTTPException(400, "Decryption password is required")

    _cancel_event.clear()
    _state.status = "downloading"
    _state.kind = "restore"
    _state.trigger = "manual"
    _state.provider = provider
    _state.progress_pct = 0.0
    _state.bytes_done = 0
    _state.bytes_total = 0
    _state.speed_bps = 0.0
    _state.eta_seconds = None
    _state.detail = f"Downloading {filename} from {provider}"
    _state.error = None
    _state.cancellable = True
    _state.started_at = time.time()
    _state.finished_at = None
    _state.results = {}

    from app.core import proxmox_power

    await proxmox_power.power_manager.on_new_node_job("cloud_backup", is_agent=False)
    asyncio.create_task(_run_restore(provider, filename, effective_pw))
    return get_overview()


async def _run_restore(provider: str, filename: str, password: str) -> None:
    m = _ARCHIVE_RE.fullmatch(filename)
    assert m is not None
    comp = m.group(2)
    ts = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    restore_dir: Path | None = None
    media_backup: Path | None = None
    moved_whole_dir = False

    try:
        work_parent = _resolve_work_dir()
        restore_dir = work_parent / f"restore-{ts}"
        restore_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        archive_path = restore_dir / filename
        sidecar_path = restore_dir / _sidecar_name(filename)
        remote = _remote_base(provider)

        # 1. Download archive (+ optional sidecar)
        _state.status = "downloading"
        _state.cancellable = True
        flags = _rclone_transfer_flags(provider)
        rc_dl, out_dl, err_dl = await _run_rclone(
            ["copyto", f"{remote}/{filename}", str(archive_path), *flags],
            timeout=0,
            on_stats=_make_stats_updater(0),
            cancellable=True,
        )
        if _cancel_event.is_set():
            raise InterruptedError("Restore cancelled")
        if rc_dl != 0 or not archive_path.is_file():
            raise RuntimeError(f"Download failed: {(err_dl or out_dl).strip()[:300]}")

        sidecar: dict[str, Any] = {}
        rc_sc, _o, _e = await _run_rclone(["copyto", f"{remote}/{_sidecar_name(filename)}", str(sidecar_path)], timeout=30)
        if rc_sc == 0 and sidecar_path.is_file():
            try:
                sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
            except Exception:
                sidecar = {}

        # 2. Verify password, checksum, decrypt, extract, verify DB + media
        _state.status = "verifying"
        _state.detail = "Verifying password and archive integrity"
        _state.bytes_done = 0
        _state.bytes_total = archive_path.stat().st_size
        _state.progress_pct = 0.0
        _state.speed_bps = 0.0
        _state.eta_seconds = None
        _state.cancellable = True

        await asyncio.to_thread(backup_crypto.verify_encrypted_file, archive_path, password)

        expected_archive_sha = sidecar.get("archive_sha256")
        if expected_archive_sha:
            actual_sha = await asyncio.to_thread(_sha256_file, archive_path)
            if actual_sha != expected_archive_sha:
                raise RuntimeError("Downloaded archive SHA-256 mismatch")

        _state.detail = "Decrypting and extracting backup"
        extracted_dir = restore_dir / "extracted"
        await asyncio.to_thread(_decrypt_and_extract, archive_path, extracted_dir, password, comp)

        manifest_path = extracted_dir / "manifest.json"
        if not manifest_path.is_file():
            raise RuntimeError("Backup archive is missing manifest.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        db_info = _parse_db_url()
        dump_path = await asyncio.to_thread(_verify_db_dump, extracted_dir, db_info, manifest)

        extracted_media = extracted_dir / "media"
        expected_media_files = int(manifest.get("media_file_count") or 0)
        if expected_media_files > 0:
            if not extracted_media.is_dir():
                raise RuntimeError("Backup archive is missing media directory")
            actual_files = sum(1 for _dp, _dn, fns in os.walk(extracted_media, followlinks=True) for _fn in fns)
            if actual_files != expected_media_files:
                raise RuntimeError(f"Extracted media file count mismatch: got {actual_files}, expected {expected_media_files}")

        # 3. Apply phase (non-cancellable commit point)
        _state.status = "applying"
        _state.cancellable = False
        _state.progress_pct = 99.0
        _state.detail = "Applying restored media and database"

        from app.core.blender_scene import scene_manager
        from app.core.queue import job_queue

        await scene_manager.shutdown()
        await job_queue.stop()
        await engine.dispose()

        media_root = Path(get_settings().media_dir).resolve()
        if extracted_media.is_dir():
            media_backup, moved_whole_dir = await asyncio.to_thread(
                _swap_media_in, extracted_media, media_root, restore_dir, ts
            )

        try:
            await asyncio.to_thread(_restore_database, dump_path, db_info)
        except Exception:
            await asyncio.to_thread(_rollback_media, media_root, media_backup, moved_whole_dir)
            await job_queue.start()
            raise

        extracted_env = extracted_dir / "env"
        if extracted_env.is_file():
            await asyncio.to_thread(_merge_restored_env, extracted_env)

        await asyncio.to_thread(_clear_cache_dir)

        if media_backup and media_backup.exists():
            shutil.rmtree(media_backup, ignore_errors=True)
        if restore_dir and restore_dir.exists():
            shutil.rmtree(restore_dir, ignore_errors=True)
            restore_dir = None

        st = _load_local_state()
        st["last_restore"] = {
            "at": datetime.now().astimezone().isoformat(),
            "provider": provider,
            "filename": filename,
            "ok": True,
        }
        _save_local_state(st)

        _state.finished_at = time.time()
        _state.progress_pct = 100.0
        if os.environ.get("INVOCATION_ID"):
            _state.status = "restarting"
            _state.detail = "Restore complete; restarting service"

            def _delayed_exit() -> None:
                time.sleep(1.5)
                os._exit(1)

            threading.Thread(target=_delayed_exit, daemon=True).start()
        else:
            await job_queue.start()
            _state.status = "done"
            _state.detail = "Restore complete"

    except InterruptedError:
        _state.status = "error"
        _state.error = "Cancelled"
        _state.detail = "Cancelled"
        _state.cancellable = False
        _state.finished_at = time.time()
    except backup_crypto.WrongPasswordError as exc:
        _state.status = "error"
        _state.error = str(exc)
        _state.detail = "Wrong decryption password"
        _state.cancellable = False
        _state.finished_at = time.time()
    except Exception as exc:
        logger.exception("Cloud restore failed")
        _state.status = "error"
        _state.error = str(exc)
        _state.detail = "Restore failed"
        _state.cancellable = False
        _state.finished_at = time.time()
    finally:
        if restore_dir and restore_dir.exists():
            shutil.rmtree(restore_dir, ignore_errors=True)


# ---------- Weekly scheduler ----------


async def scheduler_loop() -> None:
    """Poll once a minute and trigger a weekly backup when due and idle."""
    while True:
        try:
            await asyncio.sleep(60)
            cfg = get_config()
            if not cfg["enabled"] or not cfg["has_password"]:
                continue
            if not _configured_providers() or not find_rclone():
                continue
            if is_active() or storage_migration.get_status().get("status") in ("copying", "verifying"):
                continue

            st = _load_local_state()
            now = datetime.now().astimezone()
            raw_next = st.get("next_run_at")
            if not raw_next:
                st["next_run_at"] = compute_next_run(cfg["schedule_day"], cfg["schedule_hour"], now).isoformat()
                _save_local_state(st)
                continue

            try:
                next_dt = datetime.fromisoformat(raw_next)
                if next_dt.tzinfo is None:
                    next_dt = next_dt.astimezone()
            except ValueError:
                st["next_run_at"] = compute_next_run(cfg["schedule_day"], cfg["schedule_hour"], now).isoformat()
                _save_local_state(st)
                continue

            if now < next_dt:
                continue

            active_jobs = await _has_active_generation_jobs()
            if active_jobs > 0:
                continue

            # Advance next_run_at BEFORE starting so a restart never double-triggers.
            st["next_run_at"] = compute_next_run(cfg["schedule_day"], cfg["schedule_hour"], now).isoformat()
            _save_local_state(st)
            await start_backup(trigger="scheduled")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in cloud backup scheduler loop")
