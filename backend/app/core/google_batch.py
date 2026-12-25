"""Gemini Batch API: many image nodes in one half-price request to Google.

A batch can take up to a day, so its jobs never sit in the in-process queue
(a handful of worker slots): they are ordinary `running` Job rows marked
`gbatch:<batch id>`, and this module's own loop sends the request, polls it and
delivers the results. Everything needed to go on after a restart is in the
`google_batches` row. Creating a batch isn't idempotent, so a submission that
was cut off is looked up by its display name, never sent again.
"""
import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select

from app.core import google_budget, google_nodes, node_metadata
from app.core.node_types import resolve_effective_template
from app.core.ws_manager import ws_manager
from app.db.base import async_session_maker
from app.db.models import GoogleBatch, Job, JobStatusEnum, Node, NodeStatus, Track

logger = logging.getLogger(__name__)

API = "https://generativelanguage.googleapis.com"
MARK = "gbatch:"
NODE_TYPE = "native.google_image"
POLL_SECONDS = 60
INLINE_LIMIT = 18_000_000  # Google takes requests in the body up to 20 MB; above that, a file
_wake = asyncio.Event()


def is_batch_job(job: Job) -> bool:
    return (job.external_job_id or "").startswith(MARK)


def wants_batch(node: Node) -> bool:
    return node.node_type == NODE_TYPE and bool((node.params or {}).get("batch"))


async def create(db, nodes: list[Node], chat_id: str | None = None) -> list[dict]:
    """Queue these (already validated) image nodes: one batch per model."""
    from app.config import get_settings
    groups: dict[str, list[tuple[Node, Job]]] = {}
    for node in nodes:
        params = google_nodes._params("image", node.params or {})
        for old in (await db.scalars(select(Job).where(Job.node_id == node.id))).all():
            await db.delete(old)
        for i in range(max(1, min(node.requested_variants, get_settings().max_variants_per_node))):
            job = Job(id=uuid.uuid4(), node_id=node.id, variant_index=i, status=JobStatusEnum.running,
                      started_at=datetime.now(UTC))
            db.add(job)
            groups.setdefault(params["model"], []).append((node, job))
        node.status = NodeStatus.running
        node.error = None
    out = []
    for model, members in groups.items():
        row = GoogleBatch(id=uuid.uuid4(), chat_id=chat_id, model=model, state="queued",
                          job_ids=[str(job.id) for _, job in members])
        for _, job in members:
            job.external_job_id = MARK + str(row.id)
        db.add(row)
        out.append({"batch_id": str(row.id), "model": model, "requests": len(members)})
    await db.commit()
    for node in nodes:
        track = await db.get(Track, node.track_id)
        await ws_manager.broadcast(str(track.project_id), {"type": "node", "node_id": str(node.id), "status": "running"})
    _wake.set()
    return out


async def _context(db, job_id: str):
    job = await db.get(Job, uuid.UUID(job_id))
    node = await db.get(Node, job.node_id) if job else None
    track = await db.get(Track, node.track_id) if node else None
    return job, node, str(track.project_id) if track else None


async def _fail(db, job_id: str, reason: str) -> None:
    from app.worker.tasks import _fail_orphaned_job, _finalize_node_if_done
    job, node, project_id = await _context(db, job_id)
    if job is None or job.status != JobStatusEnum.running or project_id is None:
        return
    node.error = reason
    await _fail_orphaned_job(db, job, project_id, reason)
    await _finalize_node_if_done(db, node.id, project_id)


async def _fail_all(batch_id, reason: str) -> None:
    async with async_session_maker() as db:
        row = await db.get(GoogleBatch, batch_id)
        job_ids = list(row.job_ids)
        row.state = "done"
        await db.commit()
        for job_id in job_ids:
            await _fail(db, job_id, reason)


def _check(resp: httpx.Response) -> httpx.Response:
    if resp.status_code >= 400:
        logger.error("google batch: %s %s -> %s %s", resp.request.method, resp.request.url.path,
                     resp.status_code, resp.text[:3000])
        google_nodes._raise_for_google_error(resp)
    return resp


async def _request_lines(job_ids: list[str]) -> list[tuple[str, dict]]:
    from app.worker.tasks import resolve_node_inputs
    lines = []
    async with async_session_maker() as db:
        for job_id in job_ids:
            try:
                job, node, _ = await _context(db, job_id)
                if job is None or job.status != JobStatusEnum.running:
                    continue
                effective = await resolve_effective_template(db, node)
                slot_metadata: dict = {}
                inputs = await resolve_node_inputs(db, node, effective.param_schema, effective.defaults,
                                                   variant_index=job.variant_index, slot_metadata=slot_metadata)
                params = google_nodes._params("image", {k: v for k, v in inputs.items() if not isinstance(v, bytes)})
                if not str(params.get("prompt") or "").strip():
                    raise ValueError("Prompt is empty")
                job.input_metadata = node_metadata.merge(slot_metadata.values()) or None
                await db.commit()
                lines.append((job_id, google_nodes.build_request("image", params, inputs)))
            except Exception as exc:
                logger.warning("batch job %s can't be sent", job_id, exc_info=True)
                await db.rollback()
                await _fail(db, job_id, str(exc))
    return lines


async def _upload(client: httpx.AsyncClient, key: str, name: str, payload: bytes) -> str:
    start = _check(await client.post(f"{API}/upload/v1beta/files", headers={
        "x-goog-api-key": key, "X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(len(payload)), "X-Goog-Upload-Header-Content-Type": "jsonl",
    }, json={"file": {"display_name": name, "mime_type": "jsonl"}}))
    done = _check(await client.post(start.headers["x-goog-upload-url"], headers={
        "x-goog-api-key": key, "X-Goog-Upload-Offset": "0", "X-Goog-Upload-Command": "upload, finalize"}, content=payload))
    body = done.json()
    file_obj = body.get("file", body) if isinstance(body, dict) else {}
    file_obj = await google_nodes._wait_for_file_active(client, key, file_obj, label=name)
    return file_obj["name"]


async def _submit(client: httpx.AsyncClient, key: str, batch_id) -> None:
    async with async_session_maker() as db:
        row = await db.get(GoogleBatch, batch_id)
        model, job_ids = row.model, list(row.job_ids)
    lines = await _request_lines(job_ids)
    if not lines:
        return await _fail_all(batch_id, "nothing to send")
    name = f"orchestrator-{batch_id}"
    inline_bytes = sum(len(json.dumps(request)) for _, request in lines)
    mode = "inline" if inline_bytes < INLINE_LIMIT else "file"
    inline_parts = sum(
        1 for _, req in lines for c in req.get("contents", []) for part in c.get("parts", [])
        if "inlineData" in part or "inline_data" in part
    )
    sample_config = lines[0][1].get("generationConfig")
    logger.info(
        "google batch %s: submitting model=%s mode=%s count=%d bytes=%d sample_config=%s inline_parts=%d",
        batch_id, model, mode, len(lines), inline_bytes, json.dumps(sample_config), inline_parts,
    )
    try:
        if mode == "inline":
            source = {"requests": {"requests": [{"request": request, "metadata": {"key": k}} for k, request in lines]}}
        else:
            payload = "".join(json.dumps({"key": k, "request": request}) + "\n" for k, request in lines).encode()
            source = {"fileName": await _upload(client, key, name, payload)}
        await _set(batch_id, state="submitting")
        created = _check(await client.post(
            f"{API}/v1beta/models/{model}:batchGenerateContent",
            headers={"x-goog-api-key": key},
            json={"batch": {"displayName": name, "inputConfig": source}},
        ))
    except RuntimeError as exc:  # Google said no: nothing was created
        return await _fail_all(batch_id, str(exc))
    await _set(batch_id, state="polling", name=created.json()["name"])


async def _set(batch_id, **values) -> None:
    async with async_session_maker() as db:
        row = await db.get(GoogleBatch, batch_id)
        for k, v in values.items():
            setattr(row, k, v)
        await db.commit()


async def _adopt(client: httpx.AsyncClient, key: str, batch_id, created_at) -> None:
    """A submission cut off before Google's answer was stored."""
    listed = _check(await client.get(f"{API}/v1beta/batches", headers={"x-goog-api-key": key}, params={"pageSize": 100})).json()
    for item in listed.get("operations") or listed.get("batches") or []:
        meta = item.get("metadata") or item
        if (meta.get("displayName") or meta.get("display_name")) == f"orchestrator-{batch_id}":
            return await _set(batch_id, state="polling", name=item["name"])
    if created_at.replace(tzinfo=created_at.tzinfo or UTC) < datetime.now(UTC) - timedelta(minutes=15):
        await _fail_all(batch_id, "The batch submission was interrupted and Google doesn't list it. Run it again.")


async def _results(client: httpx.AsyncClient, key: str, data: dict, job_ids: list[str]) -> dict[str, dict]:
    """key -> {"response": ...} or {"error": ...} of a finished batch."""
    done = data.get("response") or data.get("dest") or (data.get("metadata") or {}).get("output") or {}
    if isinstance(done.get("output"), dict):
        done = done["output"]
    inline = done.get("inlinedResponses")
    if isinstance(inline, dict):
        inline = inline.get("inlinedResponses")
    if inline is not None:
        out: dict[str, dict] = {}
        for idx, item in enumerate(inline):
            key_name = (item.get("metadata") or {}).get("key")
            if not key_name and idx < len(job_ids):
                key_name = job_ids[idx]
            if key_name:
                out[key_name] = item
        return out
    file_name = done.get("responsesFile") or done.get("fileName")
    if not file_name:
        raise RuntimeError("Google finished the batch without results")
    raw = _check(await client.get(f"{API}/download/v1beta/{file_name}:download", headers={"x-goog-api-key": key},
                                  params={"alt": "media"})).content
    lines = (json.loads(line) for line in raw.splitlines() if line.strip())
    return {item["key"]: item for item in lines if item.get("key")}


async def _deliver(client, key, batch_id, job_id: str, item: dict) -> None:
    from app.worker.tasks import _finalize_node_if_done, _materialize_job_result
    async with async_session_maker() as db:
        row = await db.get(GoogleBatch, batch_id)
        model, chat_id = row.model, row.chat_id
        job, node, project_id = await _context(db, job_id)
        response = item.get("response")
        usd = 0.0
        if response:
            params = (node.params or {}) if node else {}
            estimate = google_nodes.estimate("image", {**params, "model": model, "batch": True})
            usage = response.get("usageMetadata")
            usd = round(google_nodes._actual("image", model, usage, estimate * 2) * google_nodes.BATCH_PRICE, 4)
            await google_nodes.record_spend("image-batch", model, usd)
        if job is None or job.status != JobStatusEnum.running or project_id is None:
            # cancelled or removed meanwhile: Google billed it all the same
            if chat_id and usd:
                await google_budget.add_spent(db, chat_id, usd)
                await db.commit()
            return
        try:
            if not response:
                err = item.get("error")
                msg = google_nodes._format_error_obj(err) if err else "Google returned an error"
                raise RuntimeError(msg)
            assets = await google_nodes.read_response(client, key, response, model, "image")
            google_nodes.tag_cost(assets, usd)
            effective = await resolve_effective_template(db, node)
            await _materialize_job_result(db, job, node, effective, effective.native.backend_cls(), job.external_job_id,
                                          project_id, assets=assets)
            await _finalize_node_if_done(db, node.id, project_id)
        except Exception as exc:
            logger.warning("batch job %s failed", job_id, exc_info=True)
            await db.rollback()
            await _fail(db, job_id, str(exc))


async def _poll(client: httpx.AsyncClient, key: str, batch_id, name: str) -> None:
    async with async_session_maker() as db:
        job_ids = list((await db.get(GoogleBatch, batch_id)).job_ids)
        jobs = [await db.get(Job, uuid.UUID(j)) for j in job_ids]
    if not any(j and j.status == JobStatusEnum.running for j in jobs):
        _check(await client.post(f"{API}/v1beta/{name}:cancel", headers={"x-goog-api-key": key}))
        return await _set(batch_id, state="done")
    data = _check(await client.get(f"{API}/v1beta/{name}", headers={"x-goog-api-key": key})).json()
    if data.get("done") is True and data.get("error"):
        return await _fail_all(batch_id, f"Google batch failed: {google_nodes._format_error_obj(data['error'])}")
    state = str(data.get("state") or (data.get("metadata") or {}).get("state") or "").rsplit("_STATE_", 1)[-1]
    if state in ("FAILED", "CANCELLED", "EXPIRED"):
        err = data.get("error")
        msg = google_nodes._format_error_obj(err) if err else ""
        return await _fail_all(batch_id, f"Google batch {state.lower()}: {msg}" if msg else f"Google batch {state.lower()}")
    if state != "SUCCEEDED":
        return
    results = await _results(client, key, data, job_ids)
    for job_id in job_ids:
        await _deliver(client, key, batch_id, job_id, results.get(job_id) or {})
    await _set(batch_id, state="done")


async def tick() -> None:
    async with async_session_maker() as db:
        rows = [(r.id, r.state, r.name, r.created_at) for r in
                (await db.scalars(select(GoogleBatch).where(GoogleBatch.state != "done"))).all()]
    if not rows:
        return
    key = await google_nodes.api_key()
    async with httpx.AsyncClient(timeout=600) as client:
        for batch_id, state, name, created_at in rows:
            try:
                if state == "queued":
                    await _submit(client, key, batch_id)
                elif state == "submitting":
                    await _adopt(client, key, batch_id, created_at)
                else:
                    await _poll(client, key, batch_id, name)
            except Exception:
                logger.exception("google batch %s: will retry", batch_id)


async def worker() -> None:
    while True:
        _wake.clear()
        try:
            await tick()
        except Exception:
            logger.exception("google batch loop")
        try:
            await asyncio.wait_for(_wake.wait(), POLL_SECONDS)
        except TimeoutError:
            pass
