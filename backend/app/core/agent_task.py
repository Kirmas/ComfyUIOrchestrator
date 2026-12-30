"""native.agent_task: a node that hands a job to an agent instead of running a
model -- an alternative to typing the same request into a chat.

All inputs are optional and of any kind; the person writes what to do; running
the node opens an ordinary *project chat* (so it shows up in the Agent tab and
can be followed or stopped there), gives it the task and the input assets'
ids, and waits. Whatever the agent passes to the `finish_task` MCP tool
becomes the node's output. The node never talks to Blender (or anything else)
itself: it is only the agent's entry point from the grid, and the agent uses
the same MCP tools any project chat has (live Blender scenes, view_asset, ...).

How it plugs into the job machinery (worker/tasks.py run_variant_job):
  * `agentic = True` -> its slots arrive as `AssetInput` (ids), not bytes, plus
    a `_task` dict saying which node/project this is for;
  * submit() returns quickly with the CHAT ID as the external job id (so the
    page can link a running node to its chat) and a background watcher carries
    on; the worker just polls status();
  * `retryable = False`: the worker's automatic retries would start a second
    agent on the same job and spend tokens twice;
  * `job_timeout_s = None`: no artificial deadline -- the agent works until it
    finishes, errors, or the person cancels the node/chat;
  * `recoverable = True`: a deploy/restart of the API process does not stop
    comfy-agent-runner, so recover_orphaned_jobs() reconnects the watcher for
    any in-flight task using `Job.external_job_id` (= chat id). If the node
    already ended in error (e.g. interrupted turn or an earlier restart),
    `finish_task` also accepts a late delivery by task_id or node_id and
    replaces the error with the result.
"""
import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import node_metadata
from app.core.blender import find_blender_binary
from app.core.job_backend import AssetInput, AssetRef, CapacityInfo, JobStatus
from app.core.storage import get_storage
from app.db.base import async_session_maker
from app.db.models import Asset, Job, JobStatusEnum, Node, NodeStatus, Project
from app.mcp.client import get_client, raise_for_api_error

logger = logging.getLogger(__name__)

INPUT_SLOTS = [f"input_{i}" for i in range(1, 7)]
AGENT_PROVIDERS = ("claude", "codex", "agy")
POLL_S = 3
# One nudge, then give up: an agent that stops twice without finishing is not
# going to; more prompting would only spend more tokens.
MAX_NUDGES = 1
# A project chat is MCP-only, so nothing should ask for approval; if one does,
# nobody is there to answer.
APPROVAL_PATIENCE_S = 120
RUNNER_FAILURES_BEFORE_GIVING_UP = 5
STATE_KEEP_S = 24 * 3600


@dataclass
class TaskState:
    task_id: str  # == the chat id
    node_id: str
    project_id: str
    started: float = field(default_factory=time.monotonic)
    status: str = "running"  # running | done | error | cancelled
    asset_ids: list[str] = field(default_factory=list)
    message: str = ""
    error: str | None = None
    nudges: int = 0
    recovered: bool = False
    watcher: asyncio.Task | None = None


TASKS: dict[str, TaskState] = {}
_LATE_LOCK = asyncio.Lock()


class TaskError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


async def _api(method: str, path: str, body: dict | None = None) -> dict | None:
    """This app's own REST API, in-process (the same client the MCP tools use)."""
    async with get_client() as client:
        r = await client.request(method, path, json=body)
        raise_for_api_error(r)
        return r.json() if r.content else None


def _first_line(text: str, width: int = 70) -> str:
    line = text.strip().splitlines()[0] if text.strip() else "task"
    return line if len(line) <= width else line[: width - 1] + "…"


def build_prompt(task_id: str, project_name: str, instruction: str, inputs: list[tuple[str, AssetInput]]) -> str:
    lines = [
        f"Task: {_first_line(instruction)}",
        "",
        f"This is an unattended TASK started from a node in the project \"{project_name}\". Nobody is watching "
        "this chat live and nobody will answer questions: make sensible choices and carry on.",
        "",
        "WHAT TO DO (the person's own words):",
        instruction.strip(),
        "",
    ]
    if inputs:
        lines.append("INPUTS -- library assets you can use by asset_id:")
        for label, item in inputs:
            lines.append(f"- {label}: asset_id={item.asset_id}  ({item.kind}, {item.mime_type})")
        lines.append("")
    else:
        lines += ["INPUTS: none -- create the result from the description alone.", ""]
    lines += [
        "HOW TO WORK:",
        "- To look at an input picture, mask, video or mesh: view_asset(asset_id). Judge your work by looking, not by guessing.",
    ]
    if find_blender_binary() is not None:
        lines += [
            "- For 3D (meshes, rigs, animation): call scene_help once, then scene_create(asset_ids=[...]) and work "
            "with scene_run / scene_render / scene_info. LOOK at a scene_render after every real change. Export "
            "each result with scene_export (it returns an asset id) and scene_destroy your scenes when done.",
        ]
    lines += [
        "- Other orchestrator tools are available too, but do NOT place anything in the grid yourself: the "
        "node's output is exactly what you hand to finish_task.",
        "",
        "WHEN DONE -- required:",
        f'finish_task(task_id="{task_id}", asset_ids=[...], message="what you did, in a sentence or two").',
        "Pass one asset per distinct result; if there are several the person will pick between them. If you "
        "cannot complete the task, still call finish_task with asset_ids=[] and a message saying why -- "
        "do not just stop.",
    ]
    return "\n".join(lines)


def build_task_prompt(chat_id: str, project_name: str, inputs: dict) -> str:
    instruction = (inputs.get("instruction") or "").strip()
    if not instruction:
        raise TaskError("Write what the agent should do in the instruction field.")
    labelled = [(f"Input {i}", inputs[name]) for i, name in enumerate(INPUT_SLOTS, 1)
                if isinstance(inputs.get(name), AssetInput)]
    return build_prompt(chat_id, project_name, instruction, labelled)


async def revise_agent_task(chat_id: str, project_name: str, inputs: dict) -> bool:
    meta = await _chat_meta(chat_id)
    if not meta or not meta.get("supports_task_updates"):
        return False
    result = await _api("POST", f"/api/agent-chats/{chat_id}/messages", {
        "text": build_task_prompt(chat_id, project_name, inputs), "task_update": True, "origin": "system",
    })
    return bool(result and result.get("task_updated"))


async def _chat_meta(chat_id: str) -> dict | None:
    try:
        async with get_client() as client:
            response = await client.get(f"/api/agent-chats/{chat_id}")
            if response.status_code == 404:
                return {}
            raise_for_api_error(response)
            return response.json()
    except Exception as exc:  # the runner being briefly unreachable is not the end of a task
        logger.warning("agent task %s: cannot read chat: %s", chat_id, exc)
        return None


async def chat_provider(chat_id: str) -> str | None:
    """The provider id of an existing agent chat, if valid."""
    meta = await _chat_meta(chat_id)
    provider = (meta.get("provider") or "").strip() if meta else ""
    return provider if provider in AGENT_PROVIDERS else None


def _waiting_for_quota(meta: dict) -> bool:
    return meta.get("status") == "error" and meta.get("quota_reset_at") is not None


async def existing_agent_task(db: AsyncSession, node: Node) -> tuple[Job | None, str] | None:
    if node.node_type != "native.agent_task":
        return

    # Check the persisted chat even when an earlier watcher marked the node
    # failed. Starting again would delete that job and its link to the chat.
    job = await db.scalar(
        select(Job).where(Job.node_id == node.id).order_by(Job.created_at.desc()).limit(1)
    )
    if node.status in (NodeStatus.queued, NodeStatus.running):
        if job is None or job.status not in (JobStatusEnum.pending, JobStatusEnum.waiting_for_backend, JobStatusEnum.running):
            return None, node.status.value
    if job is None or not job.external_job_id:
        if node.status in (NodeStatus.queued, NodeStatus.running):
            return None, node.status.value
        return
    chat_id = job.external_job_id
    meta = await _chat_meta(chat_id)
    if meta is None:
        raise TaskError(f"Cannot verify the status of agent chat {chat_id}. Try again when the runner is reachable.", 503)
    if _waiting_for_quota(meta):
        return job, "auto_resume_pending" if meta.get("auto_resume_on_reset") else "waiting_for_quota"
    if meta.get("status") in ("running", "awaiting_approval"):
        return job, meta["status"]
    if meta and job.status == JobStatusEnum.done:
        return job, "done"
    if node.status in (NodeStatus.queued, NodeStatus.running):
        return job, node.status.value
    if job.status == JobStatusEnum.error and meta.get("status") in ("error", "idle", "interrupted"):
        return job, "failed"


class AgentTaskBackend:
    agentic = True
    retryable = False
    recoverable = True
    job_timeout_s: int | None = None

    async def submit(self, execution_config: dict, inputs: dict) -> str:
        ctx = inputs.get("_task") or {}
        if not (inputs.get("instruction") or "").strip():
            raise ValueError("write what the agent should do in the instruction field")
        provider = (inputs.get("provider") or "claude").strip()
        model = (inputs.get("model") or "").strip() or None

        async with async_session_maker() as db:
            project = await db.get(Project, uuid.UUID(ctx["project_id"]))
        project_name = project.name if project else "?"

        chat = await _api("POST", "/api/agent-chats", {
            "kind": "project", "project_id": ctx["project_id"], "provider": provider, "model": model})
        chat_id = chat["id"]
        state = TaskState(task_id=chat_id, node_id=ctx.get("node_id", ""), project_id=ctx["project_id"])
        self._forget_old()
        TASKS[chat_id] = state
        try:
            from app.core.proxmox_power import power_manager

            prompt_text = build_task_prompt(chat_id, project_name, inputs)
            cancel_notice = power_manager.pop_pending_task_notice(state.node_id)
            if cancel_notice:
                prompt_text = f"{cancel_notice}\n\n{prompt_text}"
            await _api("POST", f"/api/agent-chats/{chat_id}/messages", {"text": prompt_text, "origin": "system"})
        except BaseException:  # incl. a cancel arriving mid-submit: don't leave an orphan chat behind
            TASKS.pop(chat_id, None)
            await self._try(_api("DELETE", f"/api/agent-chats/{chat_id}"))
            raise
        state.watcher = asyncio.create_task(self._watch(state))
        logger.info("agent task %s started (%s) for node %s", chat_id, provider, state.node_id)
        return chat_id

    async def reconnect(self, job_id: str, *, node_id: str, project_id: str) -> None:
        """Re-attach to an agent chat that survived an API restart (idempotent)."""
        if job_id in TASKS and TASKS[job_id].status != "error":
            return
        self._forget_old()
        state = TaskState(task_id=job_id, node_id=node_id, project_id=project_id, recovered=True)
        TASKS[job_id] = state
        state.watcher = asyncio.create_task(self._watch(state))
        logger.info("agent task %s reconnected after restart for node %s", job_id, node_id)

    @staticmethod
    def _forget_old() -> None:
        cutoff = time.monotonic() - STATE_KEEP_S
        for key in [k for k, s in TASKS.items() if s.started < cutoff and s.status != "running"]:
            TASKS.pop(key, None)

    @staticmethod
    async def _try(coro) -> None:
        try:
            await coro
        except Exception as exc:
            logger.warning("agent task: best-effort call failed: %s", exc)

    async def _watch(self, state: TaskState) -> None:
        approval_since: float | None = None
        runner_failures = 0
        try:
            while state.status == "running":
                await asyncio.sleep(POLL_S)
                if state.status != "running":
                    return
                meta = await _chat_meta(state.task_id)
                if meta is None:
                    runner_failures += 1
                    if runner_failures >= RUNNER_FAILURES_BEFORE_GIVING_UP:
                        self._fail(state, "the agent runner stopped answering")
                        return
                    continue
                runner_failures = 0
                if not meta:
                    self._fail(state, "the agent chat was deleted")
                    return
                if _waiting_for_quota(meta):
                    continue
                status = meta.get("status")
                if status == "awaiting_approval":
                    approval_since = approval_since or time.monotonic()
                    if time.monotonic() - approval_since > APPROVAL_PATIENCE_S:
                        await self._try(_api("POST", f"/api/agent-chats/{state.task_id}/stop"))
                        self._fail(state, "the agent is waiting for an approval nobody can give in an unattended task")
                        return
                    continue
                approval_since = None
                if status in ("idle", "error", "stopped", "interrupted") and state.status == "running":
                    if status in ("stopped", "interrupted"):
                        self._fail(state, f"the agent's chat ended as '{status}' without finishing the task")
                        return
                    # A chat that ended in 'error' right across a server restart
                    # likely only failed on a transient MCP connection refusal:
                    # give it one recovery nudge with the task_id. A normal-run
                    # CLI error still fails immediately with no nudge.
                    can_nudge = (status == "idle" or (status == "error" and state.recovered)) and state.nudges < MAX_NUDGES
                    if can_nudge:
                        state.nudges += 1
                        if state.recovered:
                            nudge = (
                                f'The orchestrator server restarted while you were working, and this task is back online. '
                                f'When ready (or if an earlier finish_task failed during the restart), call '
                                f'finish_task(task_id="{state.task_id}", asset_ids=[the assets that are your result], '
                                f'message="...") -- or with asset_ids=[] and the reason if you could not do it.'
                            )
                        else:
                            nudge = (
                                f'You stopped without calling finish_task. Call it now: finish_task(task_id="{state.task_id}", '
                                'asset_ids=[the assets that are your result], message="...") -- or with asset_ids=[] and '
                                'the reason if you could not do it.'
                            )
                        await self._try(_api("POST", f"/api/agent-chats/{state.task_id}/messages", {"text": nudge, "origin": "system"}))
                        continue
                    if status == "error":
                        self._fail(state, "the agent's chat ended as 'error' without finishing the task")
                    else:
                        self._fail(state, "the agent stopped without handing in a result (finish_task was never called)")
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("agent task %s watcher failed", state.task_id)
            self._fail(state, f"internal error while waiting for the agent: {exc}")

    @staticmethod
    def _fail(state: TaskState, reason: str) -> None:
        if state.status == "running":
            state.status, state.error = "error", reason
            logger.warning("agent task %s failed: %s", state.task_id, reason)

    # ----------------------------------------------------------- JobBackend --
    async def status(self, job_id: str) -> JobStatus:
        state = TASKS.get(job_id)
        if state is None:
            return JobStatus.error
        return {"running": JobStatus.running, "done": JobStatus.done, "error": JobStatus.error,
                "cancelled": JobStatus.cancelled}[state.status]

    async def error_detail(self, job_id: str) -> str | None:
        state = TASKS.get(job_id)
        if state is None:
            return "the task is no longer known here (the server restarted); the agent's chat may still be open in the Agent tab"
        return state.error

    async def capacity(self) -> CapacityInfo:
        return CapacityInfo(is_alive=True, queue_length=0, max_queue_length=None)

    async def cancel(self, job_id: str) -> None:
        state = TASKS.get(job_id)
        if state is not None and state.status == "running":
            state.status = "cancelled"
            if state.watcher is not None and not state.watcher.done():
                state.watcher.cancel()
        await self._try(_api("POST", f"/api/agent-chats/{job_id}/stop"))

    async def result(self, job_id: str) -> list[AssetRef]:
        """The agent's chosen assets, copied so the node owns them. The agent's own
        temporary exports (marked source=blender_scene) are deleted afterwards so
        nothing is left behind in the library; any other asset -- above all an
        INPUT the agent passed straight back -- is only ever copied, never deleted."""
        state = TASKS.get(job_id)
        if state is None or state.status != "done":
            return []
        refs = await self.collect_assets(job_id, state.asset_ids, state.message)
        TASKS.pop(job_id, None)
        return refs

    @staticmethod
    async def collect_assets(job_id: str, asset_ids: list[str], message: str) -> list[AssetRef]:
        storage = get_storage()
        refs: list[AssetRef] = []
        async with async_session_maker() as db:
            temporary = []
            for asset_id in asset_ids:
                asset = await db.get(Asset, uuid.UUID(asset_id))
                if asset is None:
                    continue
                data = await asyncio.to_thread(storage.get_object, asset.storage_key)
                meta = {"from_agent_task": job_id}
                if message:
                    meta["agent_note"] = message
                if (asset.meta or {}).get("filename"):
                    meta["filename"] = asset.meta["filename"]
                refs.append(AssetRef(data=data, mime_type=asset.mime_type, kind=str(getattr(asset.kind, "value", asset.kind)), meta=meta))
                if (asset.meta or {}).get("source") == "blender_scene" and asset.node_id is None:
                    temporary.append(asset)
            for asset in temporary:
                storage.delete_object(asset.storage_key)
                await db.delete(asset)
            await db.commit()
        return refs


async def _validate_assets(asset_ids: list[str]) -> list[str]:
    deduped = list(dict.fromkeys(asset_ids))
    if not deduped:
        return []
    async with async_session_maker() as db:
        for asset_id in deduped:
            try:
                key = uuid.UUID(asset_id)
            except ValueError as exc:
                raise TaskError(f"asset {asset_id} is not a valid asset id") from exc
            if await db.get(Asset, key) is None:
                raise TaskError(f"asset {asset_id} does not exist -- pass the ids that scene_export returned")
    return deduped


async def _lookup_task_job(task_id: str) -> tuple[Job, Node] | None:
    """Resolve a task_id (chat id stored in Job.external_job_id, or a
    native.agent_task node's own UUID) to its latest (Job, Node) pair."""
    async with async_session_maker() as db:
        job = (
            await db.execute(
                select(Job)
                .join(Node, Job.node_id == Node.id)
                .where(
                    Job.external_job_id == task_id,
                    Node.node_type == "native.agent_task",
                    Node.status != NodeStatus.discarded,
                )
                .order_by(Job.created_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if job is not None:
            node = await db.get(Node, job.node_id)
            if node is not None:
                return job, node

        try:
            node_uuid = uuid.UUID(task_id)
        except ValueError:
            return None
        node = await db.get(Node, node_uuid)
        if node is None or node.node_type != "native.agent_task" or node.status == NodeStatus.discarded:
            return None
        job = (
            await db.execute(
                select(Job).where(Job.node_id == node.id).order_by(Job.created_at.desc()).limit(1)
            )
        ).scalars().first()
        if job is None:
            return None
        return job, node


def _complete_running_state(state: TaskState, deduped: list[str], clean_message: str) -> dict:
    state.message = clean_message
    if deduped:
        state.asset_ids, state.status = deduped, "done"
    else:
        state.status, state.error = "error", state.message or "the agent reported that it could not complete the task"
    logger.info("agent task %s finished: %s (%d asset(s))", state.task_id, state.status, len(deduped))
    return {"task_id": state.task_id, "status": state.status, "accepted_assets": len(state.asset_ids)}


async def claim_task_for_chat(node_id: str, chat_id: str) -> dict:
    """Attach a native.agent_task node to the caller's already-open chat instead
    of spawning a child chat. No prompt is sent and no idle watcher runs; the
    agent does the work in its current turn and calls finish_task(task_id=node_id, ...)."""
    import re
    from sqlalchemy import delete
    from app.core.node_types import resolve_effective_template
    from app.core.ws_manager import ws_manager
    from app.db.models import Track
    from app.worker.tasks import resolve_node_inputs

    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id or ""):
        raise TaskError("A valid current chat_id is required when in_current_chat=True.")
    try:
        node_uuid = uuid.UUID(node_id)
    except ValueError as exc:
        raise TaskError(f"{node_id!r} is not a valid node id") from exc

    async with async_session_maker() as db:
        node = await db.get(Node, node_uuid)
        if node is None or node.status == NodeStatus.discarded:
            raise TaskError("Node not found.", 404)
        if node.node_type != "native.agent_task":
            raise TaskError("in_current_chat is only supported for native.agent_task nodes.", 400)
        if node.status in (NodeStatus.queued, NodeStatus.running):
            raise TaskError("Node is already running.", 409)
        track = await db.get(Track, node.track_id)
        if track is None:
            raise TaskError("Track not found.", 404)
        project_id = str(track.project_id)

        effective = await resolve_effective_template(db, node)
        slot_metadata: dict = {}
        await resolve_node_inputs(
            db, node, effective.param_schema, effective.defaults,
            by_reference=True, slot_metadata=slot_metadata,
        )
        meta = node_metadata.merge(list(slot_metadata.values())) or {}
        meta[node_metadata.SELF_RUN] = True

        await db.execute(delete(Job).where(Job.node_id == node.id))
        job = Job(
            node_id=node.id,
            status=JobStatusEnum.running,
            external_job_id=chat_id,
            progress=0,
            input_metadata=meta,
        )
        db.add(job)
        node.status = NodeStatus.running
        node.error = None
        await db.commit()
        await db.refresh(job)

    await ws_manager.broadcast(project_id, {"type": "node", "node_id": str(node_uuid), "status": "running"})
    await ws_manager.broadcast(
        project_id,
        {"type": "job", "job_id": str(job.id), "node_id": str(node_uuid), "status": "running", "progress": 0},
    )
    logger.info("agent task node %s claimed by current chat %s", node_uuid, chat_id)
    return {
        "blocked": False,
        "node_id": str(node_uuid),
        "task_id": str(node_uuid),
        "agent_chat_id": chat_id,
        "status": "running",
        "in_current_chat": True,
        "hint": f'Do the work in this chat, then call finish_task(task_id="{node_uuid}", asset_ids=[...], message="...").',
    }


async def finish_task(task_id: str, asset_ids: list[str], message: str) -> dict:
    """What the agent's finish_task call does. Raises TaskError for the agent to read.

    Works in three situations:
      1. The task is currently running in memory (normal completion, or resumed
         after a server restart).
      2. The task previously ended in error (e.g. server restart, interrupted
         turn, watcher gave up) or was claimed for the current chat, and the
         agent now hands in real result asset_ids (by task_id or node_id).
      3. The task is already done and the agent hands in new non-empty
         asset_ids to replace its output (e.g. after a user follow-up).
    """
    clean_message = (message or "").strip()
    state = TASKS.get(task_id)
    if state is not None and state.status == "running":
        deduped = await _validate_assets(asset_ids)
        await _check_pending_update(task_id)
        return _complete_running_state(state, deduped, clean_message)
    if state is not None and state.status == "cancelled":
        raise TaskError("this task was cancelled", 409)
    if state is not None and state.status == "done" and not asset_ids:
        raise TaskError("this task is already done", 409)
    if state is not None and state.status == "error" and not asset_ids:
        raise TaskError("this task is already error", 409)

    # Late delivery / error-override / self-run / replace-done path (serialized
    # so two rapid calls can't materialize the same job twice).
    async with _LATE_LOCK:
        found = await _lookup_task_job(task_id)
        if found is None:
            raise TaskError(
                "no task found with that id -- it may have been deleted, re-run, or never existed", 404
            )
        job, node = found
        resolved_task_id = job.external_job_id or task_id
        is_self_run = node_metadata.is_self_run(job.input_metadata)

        # Caller may have passed node_id for a task that IS currently running
        # in memory (not applicable to self-run tasks, which share chat_id).
        if not is_self_run:
            live = TASKS.get(resolved_task_id)
            if live is not None and live.status == "running":
                deduped = await _validate_assets(asset_ids)
                await _check_pending_update(resolved_task_id)
                return _complete_running_state(live, deduped, clean_message)

        if job.status == JobStatusEnum.cancelled:
            raise TaskError("this task was cancelled", 409)

        was_done = job.status == JobStatusEnum.done
        deduped = await _validate_assets(asset_ids)
        if not deduped:
            if was_done:
                raise TaskError(
                    "this task is already done; pass non-empty asset_ids to replace its result", 409
                )
            raise TaskError(
                "this task already failed; pass non-empty asset_ids to replace the error with a result", 409
            )
        if not is_self_run:
            await _check_pending_update(resolved_task_id)

        from app.worker.tasks import materialize_late_agent_result

        try:
            await materialize_late_agent_result(
                str(job.id), resolved_task_id, deduped, clean_message, allow_replace=was_done
            )
        except LookupError as exc:
            raise TaskError(str(exc), 404) from exc
        except RuntimeError as exc:
            raise TaskError(str(exc), 409) from exc

        if not is_self_run:
            TASKS.pop(resolved_task_id, None)
        logger.info(
            "agent task %s (node %s) %s with %d asset(s)",
            resolved_task_id, node.id,
            "replaced done result" if was_done else ("finished self-run" if is_self_run else "recovered from error"),
            len(deduped),
        )
        out = {
            "task_id": resolved_task_id,
            "node_id": str(node.id),
            "status": "done",
            "accepted_assets": len(deduped),
        }
        if was_done:
            out["replaced_existing"] = True
        elif not is_self_run:
            out["recovered_from_error"] = True
        return out


async def _check_pending_update(chat_id: str) -> None:
    meta = await _chat_meta(chat_id)
    if meta and any(item.get("task_update") for item in meta.get("queue") or []):
        raise TaskError("The node has revised instructions queued in this chat. End this turn so they can be delivered, then finish the updated task.", 409)
