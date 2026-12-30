"""Proxmox VE host power management (graceful host shutdown from inside the VM).

Supports two entry points into one shared state machine:
- Settings UI: configure Proxmox API token (persisted in backend/.env), test
  connection/permissions, schedule "shutdown when idle", trigger immediate
  shutdown, or cancel.
- MCP tools (`schedule_server_shutdown`, `cancel_server_shutdown`,
  `get_server_shutdown_status`): lets an agent honour "finish the task and
  shut down the server". Blocked whenever Night Mode is active or when called
  by a night-report chat.

Safety guarantees:
- An agent can never trigger an immediate shutdown: it always enters
  `waiting_idle` (waiting for its own turn and any already-running jobs/chats
  to finish) -> `countdown` (default 60 s, Web Push sent, Cancel banner shown)
  -> Proxmox `POST /api2/json/nodes/{node}/status` with `command=shutdown`.
- Any NEW work started while shutdown is scheduled (`waiting_idle` or
  `countdown`) automatically cancels the shutdown. When a new chat turn or
  agent task cancels it, the orchestrator injects a note into that chat telling
  the agent about the cancelled shutdown so it can re-schedule when done.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import quote, urlparse

import httpx
from fastapi import HTTPException
from sqlalchemy import select

from app.config import get_settings
from app.core import env_file, push, storage_migration
from app.db.base import async_session_maker
from app.db.models import Job, JobStatusEnum, TripoDelivery

logger = logging.getLogger(__name__)

PowerState = Literal["idle", "waiting_idle", "countdown", "shutting_down", "error"]

_ACTIVE_JOB_STATUSES = (
    JobStatusEnum.pending,
    JobStatusEnum.waiting_for_backend,
    JobStatusEnum.running,
)
_ACTIVE_CHAT_STATUSES = {"running", "queued", "awaiting_approval"}
_NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MIN_DELAY_S = 10
_MAX_DELAY_S = 600
_MONITOR_POLL_S = 2.0


def _clamp_delay(value: int | None) -> int:
    raw = get_settings().proxmox_shutdown_delay_seconds if value is None else value
    return max(_MIN_DELAY_S, min(_MAX_DELAY_S, int(raw)))


def _normalize_url(url: str) -> str:
    clean = url.strip().rstrip("/")
    if not clean:
        return ""
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Proxmox URL must start with http:// or https:// and include a host")
    return clean


def _normalize_node(node: str) -> str:
    clean = node.strip()
    if clean and not _NODE_RE.fullmatch(clean):
        raise ValueError("Proxmox node name contains invalid characters")
    return clean


def is_configured() -> bool:
    s = get_settings()
    return bool(s.proxmox_url.strip() and s.proxmox_node.strip() and s.proxmox_token_id.strip() and s.proxmox_token_secret.strip())


def get_config() -> dict:
    s = get_settings()
    return {
        "url": s.proxmox_url,
        "node": s.proxmox_node,
        "token_id": s.proxmox_token_id,
        "has_token_secret": bool(s.proxmox_token_secret.strip()),
        "verify_ssl": s.proxmox_verify_ssl,
        "delay_seconds": _clamp_delay(s.proxmox_shutdown_delay_seconds),
        "configured": is_configured(),
    }


def update_config(
    *,
    url: str | None = None,
    node: str | None = None,
    token_id: str | None = None,
    token_secret: str | None = None,
    clear_token_secret: bool = False,
    verify_ssl: bool | None = None,
    delay_seconds: int | None = None,
) -> dict:
    if url is not None:
        env_file.set_env_var("PROXMOX_URL", _normalize_url(url))
    if node is not None:
        env_file.set_env_var("PROXMOX_NODE", _normalize_node(node))
    if token_id is not None:
        clean_tid = token_id.strip()
        if clean_tid and ("!" not in clean_tid or "=" in clean_tid or "\n" in clean_tid):
            raise ValueError("API Token ID should look like user@realm!tokenname (without the secret)")
        env_file.set_env_var("PROXMOX_TOKEN_ID", clean_tid)
    if clear_token_secret:
        env_file.set_env_var("PROXMOX_TOKEN_SECRET", "")
    elif token_secret is not None and token_secret.strip():
        clean_sec = token_secret.strip()
        if "\n" in clean_sec or "\r" in clean_sec:
            raise ValueError("API Token Secret contains invalid characters")
        env_file.set_env_var("PROXMOX_TOKEN_SECRET", clean_sec)
    if verify_ssl is not None:
        env_file.set_env_var("PROXMOX_VERIFY_SSL", "true" if verify_ssl else "false")
    if delay_seconds is not None:
        env_file.set_env_var("PROXMOX_SHUTDOWN_DELAY_SECONDS", str(_clamp_delay(delay_seconds)))
    get_settings.cache_clear()
    return get_config()


def _proxmox_client() -> tuple[httpx.AsyncClient, str]:
    s = get_settings()
    if not is_configured():
        raise HTTPException(400, "Proxmox host is not configured yet (set URL, node, and API token in Settings)")
    base_url = s.proxmox_url.strip().rstrip("/")
    node = s.proxmox_node.strip()
    auth = f"PVEAPIToken={s.proxmox_token_id.strip()}={s.proxmox_token_secret.strip()}"
    client = httpx.AsyncClient(
        base_url=base_url,
        headers={"Authorization": auth},
        verify=s.proxmox_verify_ssl,
        timeout=httpx.Timeout(15.0),
    )
    return client, node


async def test_connection() -> dict:
    """Verify Proxmox API reachability, token auth, and Sys.PowerMgmt privilege
    on /nodes/{node}. Works even with a least-privilege token that does not
    have Sys.Audit on the node."""
    client, node = _proxmox_client()
    node_path = f"/nodes/{node}"
    try:
        async with client:
            ver_res = await client.get("/api2/json/version")
            if ver_res.status_code == 401:
                return {"ok": False, "detail": "Authentication failed (401): check API Token ID and Secret"}
            if ver_res.status_code != 200:
                return {"ok": False, "detail": f"Proxmox /version returned HTTP {ver_res.status_code}: {ver_res.text[:200]}"}
            ver_data = ver_res.json().get("data") or {}
            version = ver_data.get("version") or ver_data.get("release") or "unknown"

            has_power_mgmt: bool | None = None
            granted_perms: list[str] = []
            perm_res = await client.get("/api2/json/access/permissions", params={"path": node_path})
            if perm_res.status_code == 200:
                perms_root = perm_res.json().get("data") or {}
                node_perms = perms_root.get(node_path) or {}
                # In Proxmox /access/permissions, a privilege's presence as a
                # key means it is granted; its value (0 or 1) is only the
                # propagate flag, not allow/deny.
                granted_perms = sorted(node_perms.keys())
                has_power_mgmt = "Sys.PowerMgmt" in node_perms

            # Optional node status probe: succeeds when Sys.Audit is also
            # granted, 403 is normal for a Sys.PowerMgmt-only token.
            node_reachable: bool | None = None
            st_res = await client.get(f"/api2/json/nodes/{quote(node, safe='')}/status")
            if st_res.status_code == 200:
                node_reachable = True
            elif st_res.status_code in (404, 500):
                return {
                    "ok": False,
                    "version": version,
                    "has_power_mgmt": has_power_mgmt,
                    "detail": f"Node {node!r} not found or unreachable (HTTP {st_res.status_code})",
                }

            if has_power_mgmt is False:
                hint = ""
                token_user = get_settings().proxmox_token_id.split("!", 1)[0]
                if token_user and token_user != "root@pam":
                    hint = f" (With Privilege Separation on, BOTH user '{token_user}' AND the token must hold Sys.PowerMgmt on {node_path}.)"
                return {
                    "ok": False,
                    "version": version,
                    "has_power_mgmt": False,
                    "node_reachable": node_reachable,
                    "granted_perms": granted_perms,
                    "detail": f"Connected to Proxmox {version}, but token lacks Sys.PowerMgmt on {node_path}{hint}",
                }

            return {
                "ok": True,
                "version": version,
                "has_power_mgmt": has_power_mgmt,
                "node_reachable": node_reachable,
                "detail": f"Connected to Proxmox VE {version} (node {node}, Sys.PowerMgmt OK)",
            }
    except httpx.HTTPError as exc:
        return {"ok": False, "detail": f"Connection error: {exc}"}


async def trigger_proxmox_shutdown() -> None:
    """Send graceful host shutdown to Proxmox VE (stops all VMs/LXCs first)."""
    client, node = _proxmox_client()
    async with client:
        res = await client.post(
            f"/api2/json/nodes/{quote(node, safe='')}/status",
            data={"command": "shutdown"},
        )
    if res.status_code not in (200, 202):
        raise RuntimeError(f"Proxmox shutdown failed (HTTP {res.status_code}): {res.text[:300]}")


@dataclass
class ActivitySnapshot:
    active_job_ids: set[str] = field(default_factory=set)
    active_tripo_ids: set[str] = field(default_factory=set)
    active_chat_ids: set[str] = field(default_factory=set)
    active_chat_titles: dict[str, str] = field(default_factory=dict)
    migration_active: bool = False
    cloud_backup_active: bool = False
    night_active: bool = False
    runner_reachable: bool = True

    @property
    def all_job_ids(self) -> set[str]:
        return self.active_job_ids | {f"tripo:{tid}" for tid in self.active_tripo_ids}

    @property
    def is_idle(self) -> bool:
        return not (
            self.active_job_ids
            or self.active_tripo_ids
            or self.active_chat_ids
            or self.migration_active
            or self.cloud_backup_active
        )

    def blockers(self) -> list[str]:
        items: list[str] = []
        if self.active_chat_ids:
            items.append(f"chats:{len(self.active_chat_ids)}")
        job_count = len(self.active_job_ids) + len(self.active_tripo_ids)
        if job_count:
            items.append(f"jobs:{job_count}")
        if self.migration_active:
            items.append("storage_migration")
        if self.cloud_backup_active:
            items.append("cloud_backup")
        return items


def _is_chat_active(meta: dict) -> bool:
    if meta.get("status") in _ACTIVE_CHAT_STATUSES:
        return True
    queue = meta.get("queue")
    if isinstance(queue, list) and len(queue) > 0:
        return True
    return False


async def _query_runner(path: str) -> tuple[bool, dict | list | None]:
    s = get_settings()
    try:
        async with httpx.AsyncClient(
            base_url=s.agent_runner_url,
            headers={"Authorization": f"Bearer {s.api_token}"},
            timeout=httpx.Timeout(5.0),
        ) as client:
            res = await client.get(path)
        if res.status_code == 200:
            return True, res.json()
        return False, None
    except httpx.HTTPError:
        return False, None


async def _is_night_mode_active() -> tuple[bool, bool]:
    """Returns (runner_reachable, night_active)."""
    ok, data = await _query_runner("/night")
    if not ok or not isinstance(data, dict):
        return False, False
    active = bool(data.get("accept_reports")) or bool(data.get("busy")) or int(data.get("queued") or 0) > 0
    return True, active


async def _is_report_chat(chat_id: str) -> bool:
    ok, data = await _query_runner(f"/chats/{chat_id}")
    if not ok or not isinstance(data, dict):
        return False
    return bool(data.get("report"))


async def collect_activity() -> ActivitySnapshot:
    snap = ActivitySnapshot()
    async with async_session_maker() as db:
        job_rows = (
            await db.execute(select(Job.id).where(Job.status.in_(_ACTIVE_JOB_STATUSES)))
        ).scalars().all()
        snap.active_job_ids = {str(jid) for jid in job_rows}

        from app.core.tripo_jobs import ACTIVE as TRIPO_ACTIVE_STATES

        tripo_rows = (
            await db.execute(select(TripoDelivery.id).where(TripoDelivery.state.in_(TRIPO_ACTIVE_STATES)))
        ).scalars().all()
        snap.active_tripo_ids = {str(tid) for tid in tripo_rows}

    mig = storage_migration.get_status()
    snap.migration_active = mig.get("status") in ("copying", "verifying")

    from app.core import cloud_backup

    snap.cloud_backup_active = cloud_backup.is_active()

    chats_ok, chats_data = await _query_runner("/chats")
    night_ok, night_active = await _is_night_mode_active()
    snap.runner_reachable = chats_ok or night_ok
    snap.night_active = night_active
    if chats_ok and isinstance(chats_data, list):
        for meta in chats_data:
            if not isinstance(meta, dict):
                continue
            cid = meta.get("id")
            if cid and _is_chat_active(meta):
                snap.active_chat_ids.add(str(cid))
                snap.active_chat_titles[str(cid)] = str(meta.get("title") or cid)

    return snap


def build_cancel_notice(prev_reason: str) -> str:
    reason_part = f' ("{prev_reason}")' if prev_reason else ""
    return (
        f"[orchestrator] Note: a scheduled server shutdown{reason_part} was automatically "
        "cancelled because this new chat/task started. Once you finish your task, please "
        "call schedule_server_shutdown if shutting down the server is still appropriate."
    )


class PowerManager:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.state: PowerState = "idle"
        self.reason: str = ""
        self.requested_by: Literal["user", "agent"] = "user"
        self.requested_by_chat_id: str | None = None
        self.delay_seconds: int = _MIN_DELAY_S
        self.scheduled_at: float | None = None
        self.countdown_started_at: float | None = None
        self.shutdown_at: float | None = None
        self.error: str | None = None
        self.last_cancelled_reason: str | None = None
        self.last_cancelled_at: float | None = None
        self.active_blockers: list[str] = []

        self._baseline_chats: set[str] = set()
        self._baseline_jobs: set[str] = set()
        self._baseline_nodes: set[str] = set()
        self._notified_chats: set[str] = set()
        # When a human launches a native.agent_task node while shutdown is
        # scheduled, run_node cancels shutdown first; the worker creates the
        # task chat a moment later and pops this reason so the task chat learns
        # that it cancelled a scheduled shutdown.
        self._pending_task_notices: dict[str, tuple[str, float]] = {}

    def is_scheduled(self) -> bool:
        return self.state in ("waiting_idle", "countdown")

    def _clear_schedule(self) -> None:
        self.state = "idle"
        self.reason = ""
        self.requested_by_chat_id = None
        self.scheduled_at = None
        self.countdown_started_at = None
        self.shutdown_at = None
        self.error = None
        self.active_blockers = []
        self._baseline_chats.clear()
        self._baseline_jobs.clear()
        self._baseline_nodes.clear()
        self._notified_chats.clear()

    def get_status(self) -> dict:
        now = time.time()
        remaining = max(0, int(round(self.shutdown_at - now))) if self.state == "countdown" and self.shutdown_at else None
        return {
            "state": self.state,
            "reason": self.reason,
            "requested_by": self.requested_by if self.state != "idle" else None,
            "requested_by_chat_id": self.requested_by_chat_id if self.state != "idle" else None,
            "delay_seconds": self.delay_seconds if self.state != "idle" else _clamp_delay(None),
            "scheduled_at": self.scheduled_at,
            "countdown_started_at": self.countdown_started_at,
            "shutdown_at": self.shutdown_at,
            "remaining_seconds": remaining,
            "active_blockers": list(self.active_blockers),
            "error": self.error,
            "last_cancelled_reason": self.last_cancelled_reason,
            "last_cancelled_at": self.last_cancelled_at,
        }

    async def _send_push(self, title: str, body: str) -> None:
        try:
            async with async_session_maker() as db:
                await push.send_to_all(db, title, body, url="/")
        except Exception:  # noqa: BLE001 -- push failure must never break power state
            logger.warning("Failed to send power push notification", exc_info=True)

    async def _enter_countdown_locked(self) -> None:
        now = time.time()
        self.state = "countdown"
        self.countdown_started_at = now
        self.shutdown_at = now + self.delay_seconds
        self.active_blockers = []
        title = f"Server shutdown in {self.delay_seconds}s"
        body = f"{self.reason} — open Orchestrator to cancel." if self.reason else "Open Orchestrator to cancel."
        logger.info("Power shutdown entering %ds countdown (reason=%r)", self.delay_seconds, self.reason)
        asyncio.create_task(self._send_push(title, body))

    async def _execute_shutdown_locked(self) -> None:
        self.state = "shutting_down"
        self.shutdown_at = None
        self.error = None
        logger.warning("Sending Proxmox host shutdown command (requested_by=%s, reason=%r)", self.requested_by, self.reason)
        try:
            await trigger_proxmox_shutdown()
        except Exception as exc:  # noqa: BLE001
            self.state = "error"
            self.error = str(exc)
            logger.error("Proxmox shutdown failed: %s", exc)
            asyncio.create_task(self._send_push("Server shutdown failed", str(exc)[:200]))

    async def schedule(
        self,
        *,
        reason: str = "",
        delay_seconds: int | None = None,
        requested_by: Literal["user", "agent"] = "user",
        chat_id: str | None = None,
        immediate: bool = False,
    ) -> dict:
        if not is_configured():
            raise HTTPException(400, "Proxmox host is not configured yet (set URL, node, and API token in Settings)")

        if requested_by == "agent":
            if immediate:
                raise HTTPException(403, "Agents cannot trigger immediate shutdown; only delayed idle shutdown is allowed")
            _, night_active = await _is_night_mode_active()
            if night_active:
                raise HTTPException(403, "Server shutdown is disabled while Night Mode is active")
            if chat_id and await _is_report_chat(chat_id):
                raise HTTPException(403, "Night-mode report chats cannot schedule server shutdown")

        delay = _clamp_delay(delay_seconds)
        clean_reason = (reason or "").strip()[:300]

        async with self._lock:
            if self.state == "shutting_down":
                return self.get_status()

            self.reason = clean_reason
            self.requested_by = requested_by
            self.requested_by_chat_id = chat_id
            self.delay_seconds = delay
            self.scheduled_at = time.time()
            self.countdown_started_at = None
            self.shutdown_at = None
            self.error = None
            self.last_cancelled_reason = None
            self.last_cancelled_at = None
            self._notified_chats.clear()

            if immediate:
                await self._execute_shutdown_locked()
                if self.state == "error":
                    raise HTTPException(502, self.error or "Proxmox shutdown failed")
                return self.get_status()

            snap = await collect_activity()
            if requested_by == "agent" and snap.night_active:
                self._clear_schedule()
                raise HTTPException(403, "Server shutdown is disabled while Night Mode is active")

            self._baseline_chats = set(snap.active_chat_ids)
            if chat_id:
                self._baseline_chats.add(chat_id)
            self._baseline_jobs = set(snap.all_job_ids)
            self._baseline_nodes.clear()

            # Even if the runner didn't list chat_id as running yet (e.g. a
            # race on the tool call), always wait for the calling chat to go
            # idle before starting the countdown so it finishes its reply.
            if snap.is_idle and not chat_id:
                await self._enter_countdown_locked()
            else:
                self.state = "waiting_idle"
                blockers = snap.blockers()
                if chat_id and not snap.active_chat_ids:
                    blockers = ["chats:1", *blockers]
                self.active_blockers = blockers
                logger.info(
                    "Power shutdown scheduled (waiting_idle, requested_by=%s, chat=%s, blockers=%s, reason=%r)",
                    requested_by, chat_id, blockers, clean_reason,
                )

            return self.get_status()

    async def cancel(self, *, reason: str = "Cancelled by user") -> dict:
        async with self._lock:
            if self.state == "shutting_down":
                raise HTTPException(409, "Shutdown command was already sent to Proxmox")
            was_active = self.state != "idle"
            self._clear_schedule()
            if was_active:
                self.last_cancelled_reason = reason
                self.last_cancelled_at = time.time()
                logger.info("Power shutdown cancelled: %s", reason)
            return self.get_status()

    async def on_chat_message(self, chat_id: str, text: str, *, task_update: bool = False) -> str:
        """Called from POST /api/agent-chats/{chat_id}/messages.

        If a shutdown is scheduled and this represents new work, cancels the
        shutdown and prepends a notice to the message so the agent knows it
        cancelled a scheduled shutdown and can re-schedule when finished.
        """
        if task_update:
            return text
        async with self._lock:
            if not self.is_scheduled():
                return text
            # Automated orchestrator pings (like node_watch notifying a
            # baseline chat that its watched job finished) are part of the
            # work we are waiting for, not new user tasks.
            if self.state == "waiting_idle" and chat_id in self._baseline_chats and text.startswith("[orchestrator]"):
                return text

            prev_reason = self.reason
            self._clear_schedule()
            self.last_cancelled_reason = f"New message in chat {chat_id}"
            self.last_cancelled_at = time.time()
            logger.info("Power shutdown cancelled by new message in chat %s", chat_id)

        notice = build_cancel_notice(prev_reason)
        return f"{notice}\n\n{text}" if text else notice

    async def on_new_node_job(self, node_id: str, *, is_agent: bool, node_type: str | None = None) -> None:
        """Called when a node generation or Tripo workflow starts.

        During `countdown`, ANY new job cancels shutdown.
        During `waiting_idle`, a human-started job cancels shutdown; an
        agent-started job is treated as part of the baseline agent's ongoing
        task and waited for.
        """
        async with self._lock:
            if not self.is_scheduled():
                return
            if self.state == "waiting_idle" and is_agent:
                self._baseline_nodes.add(str(node_id))
                return

            prev_reason = self.reason
            self._clear_schedule()
            self.last_cancelled_reason = f"New job started (node {node_id})"
            self.last_cancelled_at = time.time()
            if node_type == "native.agent_task":
                self._pending_task_notices[str(node_id)] = (prev_reason, time.time())
            logger.info("Power shutdown cancelled by new node job %s (is_agent=%s)", node_id, is_agent)

    def pop_pending_task_notice(self, node_id: str) -> str | None:
        """If starting this native.agent_task node cancelled a scheduled
        shutdown, return the notice text to include in its task prompt."""
        now = time.time()
        # Prune stale entries (> 5 minutes old).
        for nid in [k for k, (_, ts) in self._pending_task_notices.items() if now - ts > 300]:
            self._pending_task_notices.pop(nid, None)
        entry = self._pending_task_notices.pop(str(node_id), None)
        return build_cancel_notice(entry[0]) if entry else None

    async def _notify_chats_cancelled(self, chat_ids: set[str], prev_reason: str) -> None:
        """Best-effort message to chats that started via runner directly
        (bypassing POST /api/agent-chats/{id}/messages, e.g. handoff)."""
        notice = build_cancel_notice(prev_reason)
        s = get_settings()
        for cid in chat_ids:
            try:
                async with httpx.AsyncClient(
                    base_url=s.agent_runner_url,
                    headers={"Authorization": f"Bearer {s.api_token}"},
                    timeout=httpx.Timeout(10.0),
                ) as client:
                    await client.post(f"/chats/{cid}/messages", json={"text": notice, "origin": "system"})
            except Exception:  # noqa: BLE001
                logger.warning("Could not notify chat %s about cancelled shutdown", cid, exc_info=True)

    async def tick(self) -> None:
        """Single state-machine step (called every 2 s by monitor_loop, and
        directly by tests)."""
        chats_to_notify: tuple[set[str], str] | None = None
        async with self._lock:
            if not self.is_scheduled():
                return

            snap = await collect_activity()

            if snap.night_active:
                self._clear_schedule()
                self.last_cancelled_reason = "Night Mode became active"
                self.last_cancelled_at = time.time()
                logger.info("Power shutdown cancelled because Night Mode became active")
                return

            if self.state == "waiting_idle":
                # Any brand-new chat (not in the baseline set we are waiting
                # on) started -> cancel and inform that chat.
                new_chats = snap.active_chat_ids - self._baseline_chats
                if new_chats:
                    prev_reason = self.reason
                    self._clear_schedule()
                    self.last_cancelled_reason = f"New chat became active ({', '.join(sorted(new_chats))})"
                    self.last_cancelled_at = time.time()
                    logger.info("Power shutdown cancelled by new active chat(s): %s", sorted(new_chats))
                    chats_to_notify = (new_chats, prev_reason)
                elif snap.is_idle:
                    await self._enter_countdown_locked()
                else:
                    self.active_blockers = snap.blockers()
            elif self.state == "countdown":
                if not snap.is_idle:
                    prev_reason = self.reason
                    new_chats = set(snap.active_chat_ids)
                    self._clear_schedule()
                    self.last_cancelled_reason = f"New activity detected ({', '.join(snap.blockers())})"
                    self.last_cancelled_at = time.time()
                    logger.info("Power shutdown countdown cancelled by activity: %s", snap.blockers())
                    if new_chats:
                        chats_to_notify = (new_chats, prev_reason)
                elif self.shutdown_at is not None and time.time() >= self.shutdown_at:
                    await self._execute_shutdown_locked()

        if chats_to_notify:
            cids, prev_reason = chats_to_notify
            await self._notify_chats_cancelled(cids, prev_reason)

    async def monitor_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(_MONITOR_POLL_S)
                if self.is_scheduled():
                    await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("Unhandled error in proxmox power monitor loop")


power_manager = PowerManager()
