"""Tests for cloud backup encryption, token parsing, retention, restore, and routes.

Run with:
    backend/.venv/bin/python scripts/test_cloud_backup.py
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

# Point settings at a scratch directory BEFORE importing app modules.
_SCRATCH = Path(tempfile.mkdtemp(prefix="orch-cb-test-"))
_DB_FILE = _SCRATCH / "test.db"
_MEDIA_DIR = _SCRATCH / "media"
_CACHE_DIR = _SCRATCH / "cache"
_CB_DIR = _SCRATCH / ".cloud-backup"
_WORK_DIR = _SCRATCH / "work"
_ENV_FILE = _SCRATCH / ".env"

for d in (_MEDIA_DIR, _CACHE_DIR, _CB_DIR, _WORK_DIR):
    d.mkdir(parents=True, exist_ok=True)

_ENV_FILE.write_text(
    "\n".join(
        [
            "API_TOKEN=test-token",
            f"DATABASE_URL=sqlite+aiosqlite:///{_DB_FILE.as_posix()}",
            f"MEDIA_DIR={_MEDIA_DIR}",
            f"CACHE_DIR={_CACHE_DIR}",
            f"CLOUD_BACKUP_DIR={_CB_DIR}",
            f"CLOUD_BACKUP_WORK_DIR={_WORK_DIR}",
            "CLOUD_BACKUP_FOLDER=TestBackups",
            "CLOUD_BACKUP_KEEP=2",
            "CLOUD_BACKUP_PASSWORD=secret-backup-password",
            "CUSTOM_USER_KEY=original-value",
        ]
    )
    + "\n",
    encoding="utf-8",
)

os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.as_posix()}"
os.environ["MEDIA_DIR"] = str(_MEDIA_DIR)
os.environ["CACHE_DIR"] = str(_CACHE_DIR)
os.environ["CLOUD_BACKUP_DIR"] = str(_CB_DIR)
os.environ["CLOUD_BACKUP_WORK_DIR"] = str(_WORK_DIR)
os.environ["CLOUD_BACKUP_FOLDER"] = "TestBackups"
os.environ["CLOUD_BACKUP_KEEP"] = "2"
os.environ["CLOUD_BACKUP_PASSWORD"] = "secret-backup-password"
os.environ["API_TOKEN"] = "test-token"
# Avoid triggering the systemd restart os._exit(1) when run from a systemd-hosted shell.
os.environ.pop("INVOCATION_ID", None)

from fastapi.testclient import TestClient  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.core import backup_crypto, cloud_backup, env_file  # noqa: E402
from app.core.backup_crypto import CorruptArchiveError, WrongPasswordError  # noqa: E402
from app.db.base import Base, engine  # noqa: E402

# Redirect env_file & cloud_backup BASE_DIR env reads to our scratch .env
env_file.ENV_PATH = _ENV_FILE
cloud_backup.BASE_DIR = _SCRATCH


def test_backup_crypto() -> None:
    print("-> testing backup_crypto...")
    pw = "correct-horse-battery-staple"
    chunk = 1024

    for label, payload in (
        ("empty", b""),
        ("small", b"hello encrypted backup"),
        ("exact_chunk", os.urandom(chunk)),
        ("two_exact_chunks", os.urandom(chunk * 2)),
        ("multi_chunk", os.urandom(chunk * 3 + 17)),
    ):
        enc_path = _SCRATCH / f"crypto-{label}.enc"
        pt_len, enc_len, sha_hex = backup_crypto.encrypt_stream(io.BytesIO(payload), enc_path, pw, chunk_size=chunk)
        assert pt_len == len(payload), label
        assert enc_len == enc_path.stat().st_size, label
        assert len(sha_hex) == 64, label

        backup_crypto.verify_encrypted_file(enc_path, pw)

        out = io.BytesIO()
        dec_len = backup_crypto.decrypt_stream(enc_path, out, pw)
        assert dec_len == len(payload), label
        assert out.getvalue() == payload, label

        # Wrong password
        try:
            backup_crypto.verify_encrypted_file(enc_path, "wrong-password")
            raise AssertionError(f"Expected WrongPasswordError for {label}")
        except WrongPasswordError:
            pass

        # Truncation
        trunc = _SCRATCH / f"crypto-{label}-trunc.enc"
        raw = enc_path.read_bytes()
        trunc.write_bytes(raw[:-5])
        try:
            backup_crypto.decrypt_stream(trunc, io.BytesIO(), pw)
            raise AssertionError(f"Expected CorruptArchiveError on truncation for {label}")
        except CorruptArchiveError:
            pass

        # Trailing byte
        trail = _SCRATCH / f"crypto-{label}-trail.enc"
        trail.write_bytes(raw + b"\x00")
        try:
            backup_crypto.decrypt_stream(trail, io.BytesIO(), pw)
            raise AssertionError(f"Expected CorruptArchiveError on trailing byte for {label}")
        except CorruptArchiveError:
            pass

        # Bit flip in ciphertext (last byte of payload)
        flipped = bytearray(raw)
        flipped[-1] ^= 0x01
        flip_path = _SCRATCH / f"crypto-{label}-flip.enc"
        flip_path.write_bytes(bytes(flipped))
        try:
            backup_crypto.decrypt_stream(flip_path, io.BytesIO(), pw)
            raise AssertionError(f"Expected integrity failure on bit flip for {label}")
        except (CorruptArchiveError, WrongPasswordError):
            pass

    print("   OK")


def test_helpers() -> None:
    print("-> testing token parsing and config validators...")
    raw_json = '{"access_token":"abc123","token_type":"Bearer","refresh_token":"xyz"}'
    assert json.loads(cloud_backup.parse_rclone_token(raw_json))["access_token"] == "abc123"

    wrapped = (
        "\x1b[32mPaste the following into your remote machine --->\x1b[0m\n"
        f"{raw_json}\n"
        "<---End paste\n"
    )
    assert json.loads(cloud_backup.parse_rclone_token(wrapped))["refresh_token"] == "xyz"

    for bad in ("", "not json", '{"no_token": true}', '{"access_token": ""}'):
        try:
            cloud_backup.parse_rclone_token(bad)
            raise AssertionError(f"Should reject {bad!r}")
        except ValueError:
            pass

    assert cloud_backup._clamp_keep(99) == 2
    assert cloud_backup._clamp_keep(0) == 1
    assert cloud_backup._validate_folder("My Backups_2026") == "My Backups_2026"
    for bad_folder in ("", "../etc", "a/b", "a\\b"):
        try:
            cloud_backup._validate_folder(bad_folder)
            raise AssertionError(f"Should reject folder {bad_folder!r}")
        except ValueError:
            pass

    nxt = cloud_backup.compute_next_run(6, 3, datetime(2026, 12, 25, 12, 0).astimezone())
    assert nxt.weekday() == 6 and nxt.hour == 3

    # Connected provider with an empty in-memory cache (e.g. right after server restart)
    # must still return a list for `backups`, never None.
    rclone_conf = _CB_DIR / "rclone.conf"
    rclone_conf.write_text("[onedrive]\ntype = local\n", encoding="utf-8")
    os.chmod(rclone_conf, 0o600)
    cloud_backup._provider_cache.clear()
    try:
        ov = cloud_backup.get_overview()
        od = ov["providers"]["onedrive"]
        assert od["connected"] is True, od
        assert od["backups"] == [], f"Expected empty list, got {od['backups']!r}"
        assert ov["providers"]["gdrive"]["backups"] == []
    finally:
        rclone_conf.unlink(missing_ok=True)
        cloud_backup._provider_cache.clear()

    print("   OK")


def test_agent_forbidden_routes() -> None:
    print("-> testing agent actor 403 guards...")
    from app.main import app
    from app.mcp.client import AGENT_ACTOR_HEADER

    client = TestClient(app)
    headers = {"Authorization": "Bearer test-token", AGENT_ACTOR_HEADER: "agent"}

    r = client.get("/api/system/cloud-backup", headers=headers)
    assert r.status_code == 200, r.text

    for method, path, body in (
        ("PUT", "/api/system/cloud-backup/config", {"enabled": True}),
        ("POST", "/api/system/cloud-backup/providers/onedrive/connect", {"token": "{}"}),
        ("DELETE", "/api/system/cloud-backup/providers/onedrive", None),
        ("POST", "/api/system/cloud-backup/refresh", None),
        ("POST", "/api/system/cloud-backup/run", {}),
        ("POST", "/api/system/cloud-backup/restore", {"provider": "onedrive", "filename": "x"}),
        ("POST", "/api/system/cloud-backup/cancel", None),
    ):
        res = client.request(method, path, headers=headers, json=body)
        assert res.status_code == 403, f"{method} {path} returned {res.status_code}: {res.text}"
    print("   OK")


async def _wait_idle() -> None:
    while cloud_backup.is_active():
        await asyncio.sleep(0.1)


async def test_e2e_backup_retention_restore() -> None:
    if not cloud_backup.find_rclone():
        print("-> SKIPPING end-to-end rclone backup/restore test (rclone not installed yet)")
        return

    print("-> testing end-to-end backup, retention (<=2 on BOTH remotes), and 1-click restore...")

    # Initialize SQLite schema and seed a project + asset + media file
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    from app.db.base import async_session_maker
    from app.db.models import Asset, AssetKind, Project

    pid_u = uuid.uuid4()
    aid_u = uuid.uuid4()
    pid = str(pid_u)
    media_file = _MEDIA_DIR / "projects" / pid / "hello.txt"
    media_file.parent.mkdir(parents=True, exist_ok=True)
    media_file.write_bytes(b"original-media-bytes-12345" * 100)

    async with async_session_maker() as db:
        db.add(Project(id=pid_u, name="TestProject"))
        await db.flush()
        db.add(
            Asset(
                id=aid_u,
                project_id=pid_u,
                kind=AssetKind.image,
                storage_key=f"projects/{pid}/hello.txt",
                mime_type="text/plain",
                meta={},
            )
        )
        await db.commit()

    # Configure two local rclone remotes simulating OneDrive + Google Drive
    od_dir = _SCRATCH / "remote_onedrive"
    gd_dir = _SCRATCH / "remote_gdrive"
    od_dir.mkdir(parents=True, exist_ok=True)
    gd_dir.mkdir(parents=True, exist_ok=True)

    rclone_conf = _CB_DIR / "rclone.conf"
    rclone_conf.write_text(
        f"[onedrive]\ntype = local\n\n[gdrive]\ntype = local\n\n",
        encoding="utf-8",
    )
    os.chmod(rclone_conf, 0o600)

    # Patch _remote_base to point each provider at its own scratch dir
    def fake_remote_base(provider: str) -> str:
        base = od_dir if provider == "onedrive" else gd_dir
        return f"{provider}:{base}/TestBackups"

    with mock.patch.object(cloud_backup, "_remote_base", side_effect=fake_remote_base):
        # Run 3 consecutive backups (distinct 1-second timestamps)
        for i in range(3):
            await cloud_backup.start_backup(trigger="manual")
            await _wait_idle()
            op = cloud_backup.get_overview()["operation"]
            assert op["status"] == "done", f"backup #{i + 1} failed: {op}"
            if i < 2:
                await asyncio.sleep(1.1)

        # Verify strictly <= 2 archives on BOTH remotes
        od_archives = sorted(p.name for p in (od_dir / "TestBackups").glob("comfy-backup-*.tar.*.enc"))
        gd_archives = sorted(p.name for p in (gd_dir / "TestBackups").glob("comfy-backup-*.tar.*.enc"))
        assert len(od_archives) == 2, f"Expected 2 OneDrive backups, got {od_archives}"
        assert len(gd_archives) == 2, f"Expected 2 GDrive backups, got {gd_archives}"

        latest = od_archives[-1]
        print(f"   retained 2 backups on each remote; latest={latest}")

        # Corrupt live DB, media, and .env (and change a CLOUD_BACKUP_* setting that must be preserved!)
        media_file.write_bytes(b"corrupted!")
        extra_file = _MEDIA_DIR / "should_disappear.txt"
        extra_file.write_text("junk", encoding="utf-8")
        cache_junk = _CACHE_DIR / "stale_thumb.webp"
        cache_junk.write_bytes(b"stale")
        conn = sqlite3.connect(str(_DB_FILE))
        conn.execute("UPDATE projects SET name = 'CORRUPTED'")
        conn.commit()
        conn.close()
        env_file.set_env_vars({"CUSTOM_USER_KEY": "corrupted-value", "CLOUD_BACKUP_FOLDER": "KeepThisFolder"}, sync_environ=True)
        get_settings.cache_clear()

        # Wrong password restore must fail cleanly and leave data untouched
        await cloud_backup.start_restore(provider="onedrive", filename=latest, password="totally-wrong-password")
        await _wait_idle()
        op = cloud_backup.get_overview()["operation"]
        assert op["status"] == "error" and "password" in (op["error"] or "").lower(), op
        assert media_file.read_bytes() == b"corrupted!"

        # Valid 1-click restore from gdrive
        await cloud_backup.start_restore(provider="gdrive", filename=latest)
        await _wait_idle()
        op = cloud_backup.get_overview()["operation"]
        assert op["status"] == "done", f"restore failed: {op}"

        # Verify media, DB, cache clearing, and smart .env merge
        assert media_file.read_bytes() == b"original-media-bytes-12345" * 100
        assert not extra_file.exists()
        assert not cache_junk.exists()

        conn = sqlite3.connect(str(_DB_FILE))
        row = conn.execute("SELECT name FROM projects").fetchone()
        conn.close()
        assert row and row[0] == "TestProject", row

        env_after = env_file.read_env_map(_ENV_FILE)
        assert env_after.get("CUSTOM_USER_KEY") == "original-value", env_after
        assert env_after.get("CLOUD_BACKUP_FOLDER") == "KeepThisFolder", env_after

    print("   OK")


def main() -> None:
    try:
        test_backup_crypto()
        test_helpers()
        test_agent_forbidden_routes()
        asyncio.run(test_e2e_backup_retention_restore())
        print("ALL CLOUD BACKUP TESTS PASSED")
    finally:
        shutil.rmtree(_SCRATCH, ignore_errors=True)


if __name__ == "__main__":
    main()
