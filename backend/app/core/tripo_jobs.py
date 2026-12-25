"""Studio submissions and downloads are owned by the API worker, independently of the MCP request."""
import asyncio
import io
import json
import logging
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import jsonschema
from PIL import Image, ImageOps
from sqlalchemy import select, update

from app.api.routes.agent_chats import CHAT_ID_RE, ask_person
from app.api.routes.tripo import studio_session, verify
from app.core import node_metadata, node_watch, tripo_nodes
from app.core.storage import get_storage
from app.core.upload_type import resolve_upload
from app.core.ws_manager import ws_manager
from app.db.base import async_session_maker
from app.db.models import Asset, Node, NodeStatus, Track, TripoBudget, TripoDelivery

log = logging.getLogger(__name__)
IMAGE = {"generate_multiview_images", "split_image", "upscale_image"}
IMAGE_MIMES = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
IMAGE_LIMIT = 20 * 1024**2
MODELING = {"text_to_model", "image_to_model", "multiview_to_model"}
FETCH = {"get_model_asset": "model", "get_image_asset": "image", "get_motion_asset": "motion", "get_model_export": "export"}
FIXED = {**dict.fromkeys(FETCH, 0), "complete_model": 0, "import_model": 0, "copy_model": 0, "export_model": 0, "generate_multiview_images": 0,
         "split_image": 0, "upscale_image": 10, "uv_unwrap": 20, "generate_pbr": 5, "segment_model": 40,
         "rig_model": 20, "retarget_model": 10}
WRITES = {*IMAGE, *MODELING, *FIXED, "smart_low_poly_model", "complete_model", "remesh_model", "text_to_motion", "texture_model", "texture_upscale"}
ACTIVE = ("queued", "submitting", "polling", "exporting", "downloading")
DOWNLOAD_TRIES = 5
TERMINAL_FAILURE = {"error", "fail", "failed", "failure", "cancel", "cancelled", "canceled", "expire", "expired", "rejected"}
# Deployment runs a single uvicorn service. Serialize admission and deduplicate concurrent retries.
admission_lock = asyncio.Lock()


class DownloadFailed(Exception):
    """Studio's file host did not hand over a finished file. The result itself is safe."""
    def __init__(self, status: int | None = None):
        self.status = status
        reason = f"HTTP {status}" if status else "no connection"
        super().__init__(f"Tripo refused the file download ({reason}). The result is ready in Tripo, "
                         "nothing needs to be generated again.")


def cost(op, args):
    if op in FIXED:
        return FIXED[op]
    if op == "smart_low_poly_model":
        return (40 if args.get("quad") else 35) + (20 if args.get("smart_uv") else 0)
    if op == "text_to_motion" and len(args["segments"]) == 1:
        return 20  # multiple segments have no documented unit price
    if op == "texture_upscale":
        return 10 if args.get("texture_quality") == "detailed" else None
    if op == "remesh_model":
        return 10 if args.get("quad") else 5
    texture = {"standard": 10, "detailed": 20, "extreme": 30}.get(args.get("texture_quality", "standard"))
    if op == "texture_model" and texture is not None:
        return texture + (5 if args.get("style_image_key") else 0)
    if op in MODELING:
        version = args.get("model_version")
        base = {"v2.5-20250123": 15, "v3.0-20250812": 15, "v3.1-20260211": 15, "v3.5-20261108": 30,
                "Nexus-v1.0-20260214": 35, "Nexus-v2.0-20260801": 100}.get(version)
        if base is None or texture is None:
            return None
        return (base + (texture if args.get("texture") else 0) + (5 if args.get("pbr") else 0)
                + (5 if args.get("family") == "hd" and args.get("quad") else 0)
                + (15 if args.get("geometry_quality") == "detailed" else 0) + (30 if args.get("generate_parts") else 0))
    # No reliable unit price: never spend an allowance on this operation.
    return None


async def call(op, args):
    async with studio_session() as session:
        result = await session.call_tool("tripo_" + op, args)
    if result.isError:
        detail = " ".join(getattr(c, "text", "") for c in result.content).lower()
        if op.startswith("get_") and any(v in detail for v in ("not found", "not_found", "does not exist", "404")):
            raise FileNotFoundError(op)
        raise RuntimeError(f"Tripo rejected {op}")
    return result.structuredContent or json.loads(result.content[0].text)


def check_chat(claimed, authenticated):
    if not CHAT_ID_RE.fullmatch(claimed) or (authenticated and claimed != authenticated):
        raise ValueError("Use the current Orchestrator chat ID")


async def budget(chat_id):
    async with async_session_maker() as db:
        row = await db.get(TripoBudget, chat_id)
        return {"limit": row.ceiling if row else 0, "reserved": row.spent if row else 0,
                "remaining": max(0, row.ceiling-row.spent) if row else 0}


async def set_budget(chat_id, limit, authenticated):
    check_chat(chat_id, authenticated)
    if limit < 0 or limit > 2_000_000_000:
        raise ValueError("Invalid credit limit")
    if limit and not authenticated:
        raise ValueError("A chat-bound MCP connection is required to enable a budget")
    await ask_person(chat_id, "Tripo Studio budget",
                     f"Ліміт цього чату: {limit} Studio-кредитів за оцінкою. Уже зарезервовані витрати враховуються.",
                     {"chat_id": chat_id, "total_limit": limit})
    async with admission_lock, async_session_maker() as db:
        row = await db.get(TripoBudget, chat_id)
        if row:
            row.ceiling = limit
        else:
            db.add(TripoBudget(chat_id=chat_id, ceiling=limit, spent=0))
        await db.commit()
    return await budget(chat_id)


def summary(job):
    out = {"job_id": str(job.id), "operation": job.tool, "status": job.state, "task_id": job.task_id,
           "node_id": str(job.node_id), "estimated_credits": job.estimate, "detail": job.detail, **job.result}
    if job.chat_id and job.chat_id != "000000000000" and job.state in ACTIVE:
        out["subscribed"] = "You will be messaged in this chat when it finishes. Do not poll."
    return out


async def enqueue(chat, op, args, node_id, authenticated, *, workflow=False, confirmed=False, inherited=None, export_format=None):
    check_chat(chat, authenticated)
    if op not in WRITES:
        raise ValueError("Unsupported asset operation")
    if export_format not in (None, "glb", "fbx"):
        raise ValueError("Unsupported export format")
    schema = (await verify("tripo_" + op))["schema"]
    validation = dict(args)
    for field in ("source_model_id", "model_id", "image_id"):
        if isinstance(validation.get(field), str) and validation[field].startswith("asset:"):
            validation[field] = str(uuid.UUID(validation[field][6:]))
    jsonschema.validate(validation, schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER)
    if op in FETCH:
        key = str(node_id) + ":" + str(next(iter(args.values())))
        if op == "get_model_asset" and export_format:
            key += ":" + export_format
    else:
        key = args["idempotency_key"]
    if not key.strip() or key != key.strip():
        raise ValueError("Invalid idempotency key")
    from app.core import tripo_account
    problem = tripo_nodes.plan_error(op, args, await tripo_account.current_plan())
    if problem:
        raise ValueError(problem)
    estimate = cost(op, args)
    approved = confirmed
    while True:
        async with admission_lock, async_session_maker() as db:
            row = await db.scalar(select(TripoDelivery).where(TripoDelivery.chat_id == chat,
                                 TripoDelivery.tool == op, TripoDelivery.intent == key))
            if row:
                if row.arguments != args or (row.result.get("workflow_id") != str(node_id) if workflow else row.node_id != node_id):
                    raise ValueError("This intent already belongs to another destination or request")
                if op in FETCH and row.state in ("failed", "cancelled") and ready_files(row):
                    await restart_download(db, row)
                    if chat != "000000000000":
                        node_watch.watch([str(node_id)], chat)
                return summary(row)
            node = await db.get(Node, node_id)
            expected = tripo_nodes.PREFIX + workflow if workflow else "asset.single"
            if not node or node.node_type != expected or node.status == NodeStatus.discarded:
                raise ValueError("Choose an existing asset.single destination cell")
            track = await db.get(Track, node.track_id)
            reserved = False
            if authenticated and estimate and not approved:
                reserved = bool((await db.execute(update(TripoBudget).where(
                    TripoBudget.chat_id == chat, TripoBudget.ceiling - TripoBudget.spent >= estimate
                ).values(spent=TripoBudget.spent + estimate))).rowcount)
            if estimate == 0 or approved or reserved:
                info = {node_metadata.KEY: inherited} if inherited else {}
                if export_format:
                    info["export_format"] = export_format
                if workflow:
                    from app.worker.tasks import _claim_new_output_cell
                    from app.api.routes.nodes import _reject_if_locked
                    await _reject_if_locked(db, node)
                    if node.status in (NodeStatus.queued, NodeStatus.running):
                        raise ValueError("Workflow is already running")
                    info["workflow_id"] = str(node.id)
                    node.status = NodeStatus.running
                    node.error = None
                    node = await _claim_new_output_cell(db, node, workflow not in tripo_nodes.PICKER_OPS)
                job = TripoDelivery(chat_id=chat, tool=op, intent=key, node_id=node.id, project_id=track.project_id,
                                    arguments=args, estimate=estimate, budgeted=reserved, state="queued", result=info, next_check=0)
                db.add(job)
                await db.commit()
                from app.core.proxmox_power import power_manager
                await power_manager.on_new_node_job(str(node.id), is_agent=(chat != "000000000000"), node_type="tripo")
                if workflow:
                    for changed in (info["workflow_id"], str(node.id)):
                        await ws_manager.broadcast(str(track.project_id), {"type":"node", "node_id":changed, "status":"running"})
                if chat != "000000000000":
                    node_watch.watch([str(node_id)], chat)
                return summary(job)
        price = f"≈ {estimate} Studio-кредитів" if estimate is not None else "точна оцінка недоступна"
        await ask_person(chat, "Tripo " + op, f"{op}: {price}. Окремий дозвіл на один запуск.",
                         {"node_id": str(node_id), "operation": op, "settings": args})
        approved = True


def fit_image(data: bytes, mime: str, limit: int | None = None) -> bytes:
    """A smaller copy of a picture too big for Studio's upload; the asset itself is untouched."""
    limit = limit or IMAGE_LIMIT
    if len(data) <= limit:
        return data
    image = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    fmt = IMAGE_MIMES[mime]
    if fmt == "JPEG" and image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    elif image.mode == "P":
        image = image.convert("RGBA")
    scale = 1.0
    while True:
        # File size roughly follows pixel count; the margin makes one pass the usual case.
        scale *= (limit / len(data)) ** 0.5 * 0.95
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        out = io.BytesIO()
        image.resize(size, Image.LANCZOS).save(out, fmt, quality=95)
        data = out.getvalue()
        if len(data) <= limit or size == (1, 1):
            return data


async def upload_local(asset_id, model=False):
    async with async_session_maker() as db:
        asset = await db.get(Asset, uuid.UUID(asset_id))
        if not asset:
            raise ValueError("Local input asset does not exist")
        uploaded = (asset.meta or {}).get("tripo_uploaded_image_id")
        if uploaded and not model:
            try:
                await call("get_image_asset", {"image_id": uploaded})
                return uploaded
            except FileNotFoundError:
                pass
        data = await asyncio.to_thread(get_storage().get_object, asset.storage_key)
        mime = asset.mime_type
    if not model and mime in IMAGE_MIMES:
        data = await asyncio.to_thread(fit_image, data, mime)
    if model:
        fmt = {"model/fbx": "fbx", "model/gltf-binary": "glb", "model/stl": "stl", "model/obj": "obj"}.get(mime)
        if not fmt or not 0 < len(data) <= 100*1024**2:
            raise ValueError("Unsupported model format or size")
        op, args, content_type = "create_model_upload_grant", {"format": fmt}, "application/octet-stream"
    else:
        if mime not in IMAGE_MIMES or not 0 < len(data) <= IMAGE_LIMIT:
            raise ValueError("Unsupported reference image format or size")
        op, args, content_type = "create_image_upload_grant", {"content_type": mime}, mime
    grant = (await call(op, {**args, "size_bytes": len(data)}))["upload_grant"]
    if not grant["upload_url"].startswith("https://"):
        raise ValueError("Invalid upload grant")
    async with httpx.AsyncClient(timeout=120) as client:
        res = await client.put(grant["upload_url"], content=data, headers={"Content-Type": content_type, **grant["required_headers"]})
    if not res.is_success:
        raise RuntimeError("Tripo upload failed")
    if not model and grant.get("image_id"):
        async with async_session_maker() as db:
            asset = await db.get(Asset, uuid.UUID(asset_id))
            asset.meta = {**(asset.meta or {}), "tripo_uploaded_image_id": grant["image_id"]}
            await db.commit()
    return grant["object_key"]


class InputPending(Exception):
    pass


async def local_model(db, job, asset_id):
    asset = await db.get(Asset, uuid.UUID(asset_id))
    if not asset:
        raise ValueError("Missing local mesh")
    meta = dict(asset.meta or {})
    rid = meta.get("tripo_id")
    if rid:
        try:
            await call("get_model_asset", {"model_id": rid})
            return rid
        except FileNotFoundError:
            meta.pop("tripo_id")
    pending = meta.get("tripo_import")
    if not pending:
        key = await upload_local(asset_id, model=True)
        pending = {"key": str(uuid.uuid4()), "object": key}
        meta["tripo_import"] = pending
        asset.meta = meta.copy()
        await db.commit()
        response = await call("import_model", {"resource_key": key, "skip_normalization": True,
                              "use_original_uv": True, "idempotency_key": pending["key"]})
    elif pending.get("task"):
        response = await call("get_model_task", {"task_id": pending["task"]})
    else:
        response = await call("get_model_task_by_idempotency_key", {"creation_tool": "tripo_import_model",
                              "idempotency_key": pending["key"]})
        if not response.get("found") or response.get("admission_unconfirmed"):
            raise ValueError("Studio model import could not be confirmed")
    task = response.get("task", response)
    if task.get("status") == "success":
        rid = task["model_ids"][0]
        meta.pop("tripo_import", None)
        asset.meta = {**meta, "tripo_id": rid}
        await db.commit()
        return rid
    if task.get("status", "").lower() in {"failed","error","cancelled","expired","rejected"}:
        meta.pop("tripo_import", None)
        asset.meta = meta
        await db.commit()
        raise ValueError("Studio model import failed")
    asset.meta = {**meta, "tripo_import": {**pending, "task": task["task_id"]}}
    await db.commit()
    raise InputPending()


async def prepare(job, db=None):
    args = dict(job.arguments)
    # Namespace provider keys: two chats can both call their first job "first".
    args["idempotency_key"] = str(job.id)
    def is_local(value):
        return isinstance(value, str) and value.startswith("asset:")
    for field in ("source_model_id", "model_id"):
        if is_local(args.get(field)):
            args[field] = await local_model(db, job, args[field][6:])
    if is_local(args.get("image_id")):
        aid = args.pop("image_id")[6:]
        asset = await db.get(Asset, uuid.UUID(aid))
        meta = (asset.meta or {}) if asset else {}
        # A picture Studio made, or one already uploaded to it, is named by its image ID.
        rid = meta.get("tripo_id") or meta.get("tripo_uploaded_image_id")
        if rid and job.tool in IMAGE:
            try:
                await call("get_image_asset", {"image_id": rid})
                args["image_id"] = rid
            except FileNotFoundError:
                pass
        if "image_id" not in args:
            field = "resource_key" if job.tool in ("upscale_image", "split_image") else "image_key"
            args[field] = "asset:" + aid
    for field in ("image_key", "resource_key", "style_image_key", "front", "back", "left", "right"):
        if is_local(args.get(field)):
            args[field] = await upload_local(args[field][6:], model=job.tool == "import_model")
    if "images" in args:
        args["images"] = {k: await upload_local(v[6:]) if is_local(v) else v for k,v in args["images"].items()}
    return args


def metadata_only(value):
    """Expose stable metadata to the agent; file retrieval goes through a destination cell."""
    if isinstance(value, dict):
        return {key: metadata_only(item) for key, item in value.items()
                if not key.endswith("_url") and key != "url"}
    if isinstance(value, list):
        return [metadata_only(item) for item in value]
    return value


def outputs(task):
    """Use authoritative result IDs so temporary download URLs can be refreshed."""
    retarget = task.get("retarget_result")
    if retarget:
        return [("clip", retarget["model_id"], retarget.get("animation_clip", ""))]
    if task.get("exported_models"):
        return [("exported_model", item["model_id"], item["export_id"]) for item in task["exported_models"]]
    if task.get("export_id"):
        return [("export", task["export_id"], "")]
    if task.get("motion_id"):
        return [("motion", task["motion_id"], "")]
    items = [("model", mid, "") for mid in task.get("model_ids", [])]
    images = task.get("image_ids") or task.get("result_images") or task.get("images") or []
    if isinstance(images, dict):
        images = [{"result_key": k, "image_id": v} for k,v in images.items()]
    for image in images:
        if isinstance(image, str):
            items.append(("image", image, ""))
        else:
            items.append(("image", image["image_id"], image.get("result_key", "")))
    return items


async def file_url(kind, rid, label, task):
    if kind == "clip":
        if (task.get("retarget_result") or {}).get("download_url"):
            return task["retarget_result"]["download_url"]
        data = await call("get_model_asset", {"model_id": rid})
        for clip in data.get("model", data).get("animations", []):
            if clip.get("animation_clip") == label:
                return clip["download_url"]
        raise ValueError("Animation download unavailable")
    if kind == "exported_model":
        data = await call("get_model_export", {"export_id": label})
        return data.get("export", data)["download_url"]
    tool = "get_model_export" if kind == "export" else f"get_{kind}_asset"
    data = await call(tool, {kind + "_id": rid})
    item = data.get(kind, data)
    return item["model_url" if kind == "model" else "download_url"]


async def export_format(db, job) -> str:
    """Choose fbx for quad / FBX-sourced meshes and glb otherwise."""
    explicit = (job.result or {}).get("export_format")
    if explicit in ("fbx", "glb"):
        return explicit
    args = job.arguments or {}
    if args.get("quad") is True:
        return "fbx"
    if job.tool in MODELING:
        return "fbx" if args.get("quad") is None and args.get("model_version") == "Nexus-v2.0-20260801" else "glb"
    src = args.get("source_model_id") or args.get("resource_key")
    if isinstance(src, str) and src.startswith("asset:"):
        asset = await db.get(Asset, uuid.UUID(src[6:]))
        if asset and asset.mime_type == "model/fbx":
            return "fbx"
    return "glb"


def export_args(model_id: str, fmt: str, key: str) -> dict:
    args = {"source_model_id": model_id, "format": fmt, "idempotency_key": key}
    if fmt == "fbx":
        args.update(fbx_preset="blender", texture_packaging="embedded")
    return args


def ready_files(job) -> list[tuple[str, str, str]]:
    """The finished Studio files of a job, whether or not they were ever downloaded."""
    result = job.result or {}
    if result.get("files"):
        return [tuple(item) for item in result["files"]]
    exports = result.get("exports") or {}
    models = result.get("pending_models") or []
    if not models or not all(exports.get(rid, {}).get("export_id") for rid in models):
        return []
    return [("exported_model", rid, exports[rid]["export_id"]) for rid in models]


async def download(url: str) -> httpx.Response:
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            file = await client.get(url)
        if file.status_code == 403:
            async with httpx.AsyncClient(http2=True, timeout=180) as client:
                file = await client.get(url)
    except httpx.HTTPError as exc:
        raise DownloadFailed() from exc
    if not file.is_success or not file.content:
        raise DownloadFailed(file.status_code)
    return file


async def deliver(db, job, task):
    items = outputs(task) if task else ready_files(job)
    if not items:
        raise ValueError("Tripo returned no downloadable result IDs")
    if job.state != "downloading":
        # From here on only the download is ever repeated, never the Studio task.
        job.result = {**job.result, "files": [list(item) for item in items]}
        job.state = "downloading"
        job.detail = "downloading"
        await db.commit()
    ids = []
    views = (tripo_nodes.MULTIVIEW_RESULTS
             if job.tool == "generate_multiview_images" and len(items) == len(tripo_nodes.MULTIVIEW_RESULTS) else ())
    for index, (kind, rid, label) in enumerate(items):
        is_exported = kind == "exported_model"
        aid = uuid.uuid5(job.id, f"model:{rid}:" if is_exported else f"{kind}:{rid}:{label}")
        ids.append(str(aid))
        if await db.get(Asset, aid):
            continue
        url = await file_url(kind, rid, label, task)
        if not url.startswith("https://"):
            raise ValueError("Missing secure file URL")
        file = await download(url)
        declared = file.headers.get("content-type", "").split(";")[0]
        mime, asset_kind = resolve_upload(file.content, declared)
        node = await db.get(Node, job.node_id, populate_existing=True)
        in_cell = node and node.node_type in ("asset.single", "asset.select") and node.status != NodeStatus.discarded
        prefix = f"projects/{job.project_id}"
        if in_cell:
            prefix += f"/nodes/{node.id}"
        key = await get_storage().put_object(file.content, mime, prefix=prefix, kind=asset_kind)
        meta = {
            "tripo_id": rid,
            "tripo_result_label": "" if is_exported else label,
            "tripo_job": str(job.id),
            "extension": Path(urlsplit(url).path).suffix,
            **({"tripo_export_id": label} if is_exported else {}),
            **({"view": views[index]} if views else {}),
            **({node_metadata.KEY: job.result[node_metadata.KEY]} if job.result.get(node_metadata.KEY) else {}),
        }
        db.add(Asset(id=aid, node_id=node.id if in_cell else None, project_id=None if in_cell else job.project_id,
                     storage_key=key, mime_type=mime, kind=asset_kind,
                     selected=not (in_cell and node.node_type == "asset.select"), meta=meta))
        if in_cell:
            node.status = NodeStatus.done
        else:
            job.detail = "Destination was removed; saved to project library"
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            if await db.get(Asset, aid) is None:
                get_storage().delete_object(key)
            raise
    if job.detail != "Destination was removed; saved to project library":
        await ws_manager.broadcast(str(job.project_id), {"type": "node", "node_id": str(job.node_id), "status": "done"})
    job.result = {**job.result, "asset_ids": ids, "studio_ids": [rid for _,rid,_ in items]}
    job.state = "done"


async def advance_exports(db, job):
    models = (job.result or {}).get("pending_models", [])
    exports = dict((job.result or {}).get("exports") or {})
    fmt = await export_format(db, job)
    for rid in models:
        if exports.get(rid, {}).get("export_id"):
            continue
        entry = dict(exports.get(rid) or {})
        if rid not in exports:
            key = str(uuid.uuid5(job.id, f"export:{rid}"))
            entry = {"key": key, "format": fmt, "state": "submitting"}
            exports[rid] = entry
            job.result = {**job.result, "exports": exports}
            job.state = "exporting"
            job.detail = "exporting"
            await db.commit()
            response = await call("export_model", export_args(rid, fmt, key))
        elif entry.get("state") == "submitting":
            response = await call("get_model_task_by_idempotency_key",
                                  {"creation_tool": "tripo_export_model", "idempotency_key": entry["key"]})
            if not response.get("found") or response.get("admission_unconfirmed"):
                job.state = "uncertain"
                job.detail = "Model export submission unconfirmed; no replacement submitted"
                return
        else:
            response = await call("get_model_task", {"task_id": entry["task_id"]})
        task = response.get("task", response)
        entry["task_id"] = task["task_id"]
        entry["state"] = "polling"
        status = task.get("status", "")
        if status == "success":
            if not task.get("export_id"):
                raise ValueError("Tripo export succeeded without export_id")
            entry["export_id"] = task["export_id"]
            entry["state"] = "done"
            exports[rid] = entry
            job.result = {**job.result, "exports": exports}
            await db.commit()
        elif status.lower() in TERMINAL_FAILURE:
            entry["state"] = "failed"
            exports[rid] = entry
            job.result = {**job.result, "exports": exports}
            job.state = "failed"
            job.detail = f"export {status}"
            return
        else:
            exports[rid] = entry
            job.result = {**job.result, "exports": exports}
            job.detail = f"exporting ({status})" if status else "exporting"
            return
    await deliver(db, job, {"exported_models": [{"model_id": rid, "export_id": exports[rid]["export_id"]} for rid in models]})


async def advance(db, job):
    if job.state == "exporting":
        await advance_exports(db, job)
        return
    if job.state == "downloading":
        await deliver(db, job, None)
        return
    if job.tool in FETCH:
        if job.tool == "get_model_asset":
            job.result = {**job.result, "pending_models": [job.arguments["model_id"]], "exports": {}}
            job.state = "exporting"
            job.detail = "exporting"
            await db.commit()
            await advance_exports(db, job)
            return
        kind = FETCH[job.tool]
        value = job.arguments[kind + "_id"]
        field = kind + "_ids" if kind in ("model", "image") else kind + "_id"
        await deliver(db, job, {field: [value] if field.endswith("_ids") else value})
        return
    family = "image" if job.tool in IMAGE else "model"
    if job.state == "queued":
        args = await prepare(job, db)
        job.result = {**job.result, "submitted_at": time.time()}
        job.state = "submitting"
        await db.commit()  # after this point an interrupted write is only ever looked up
        response = await call(job.tool, args)
    elif job.state == "submitting":
        response = await call(f"get_{family}_task_by_idempotency_key",
                              {"creation_tool": "tripo_" + job.tool, "idempotency_key": str(job.id)})
        if not response.get("found") or response.get("admission_unconfirmed"):
            job.state = "uncertain"
            job.detail = "Submission unconfirmed; no replacement submitted"
            return
    else:
        response = await call(f"get_{family}_task", {"task_id": job.task_id})
    task = response.get("task", response)
    job.task_id = task["task_id"]
    job.state = "polling"
    status = task.get("status", "")
    job.detail = status
    if status == "success":
        resource = job.arguments.get("resource_key", "")
        if job.tool == "import_model" and resource.startswith("asset:") and task.get("model_ids"):
            source = await db.get(Asset, uuid.UUID(resource[6:]))
            if source:
                source.meta = {**(source.meta or {}), "tripo_id": task["model_ids"][0]}
        if task.get("model_ids") and not (task.get("retarget_result") or task.get("export_id") or task.get("motion_id")):
            job.result = {**job.result, "pending_models": list(task["model_ids"]), "exports": {}}
            job.state = "exporting"
            job.detail = "exporting"
            await db.commit()
            await advance_exports(db, job)
            return
        await deliver(db, job, task)
    elif status.lower() in TERMINAL_FAILURE:
        job.state = "failed"


async def sync_workflow(db, job):
    if job.state not in ("done", "failed", "uncertain", "cancelled"):
        return
    workflow_id = job.result.get("workflow_id")
    status = NodeStatus.done if job.state == "done" else NodeStatus.error
    error = None if status == NodeStatus.done else job.detail
    if workflow_id:
        node = await db.get(Node, uuid.UUID(workflow_id))
        if node and node.status != NodeStatus.discarded:
            node.status = status
            node.error = error
        dest = await db.get(Node, job.node_id)
        if dest and dest.status == NodeStatus.running:
            dest.status = status
            dest.error = node.error if node else job.detail
    await db.commit()
    if workflow_id:
        await ws_manager.broadcast(str(job.project_id), {"type":"node","node_id": workflow_id,"status":status.value})
    target_id = workflow_id or str(job.node_id)
    extra = (job.chat_id,) if job.chat_id and job.chat_id != "000000000000" else ()
    await node_watch.notify_finished(target_id, status.value, error, extra_chats=extra)


def download_failed(job, exc: DownloadFailed) -> None:
    """A refusal (403) ends the job at once: repeating it only looks like a bot to
    Studio's file host. Anything else gets a few tries, further and further apart."""
    tries = (job.result or {}).get("download_tries", 0) + 1
    job.result = {**job.result, "download_tries": tries}
    job.detail = str(exc)
    log.warning("Tripo job %s: download try %d failed (HTTP %s)", job.id, tries, exc.status)
    if exc.status == 403 or tries >= DOWNLOAD_TRIES:
        job.state = "failed"
        job.next_check = time.time()
    else:
        job.next_check = time.time() + 30 * 2 ** (tries - 1)


async def undelivered(db, node_id) -> list[TripoDelivery]:
    """Stopped jobs of a Tripo workflow cell whose files are ready but not in the grid, latest first."""
    dest_ids = select(Node.id).where(Node.created_by_node_id == node_id)
    jobs = (await db.scalars(select(TripoDelivery).where(TripoDelivery.node_id.in_(dest_ids))
                             .order_by(TripoDelivery.next_check.desc()))).all()
    # Whatever is still running, or already arrived, is the newer answer.
    if any(job.state in ACTIVE for job in jobs):
        return []
    jobs = [job for job in jobs if job.state in ("failed", "cancelled") and ready_files(job)]
    if not jobs or await db.scalar(select(Asset.id).where(Asset.node_id == jobs[0].node_id).limit(1)):
        return []
    # A later run of the workflow has its own cell: only the latest one is offered.
    return [job for job in jobs if job.node_id == jobs[0].node_id]


async def file_links(jobs) -> list[dict]:
    """Fresh short-lived links for the person's own browser, one per result and format."""
    links = {}
    for job in jobs:
        for kind, rid, label in ready_files(job):
            url = await file_url(kind, rid, label, {})
            if not url.startswith("https://"):
                raise ValueError("Missing secure file URL")
            path = Path(urlsplit(url).path)
            links.setdefault((rid, path.suffix), {"name": path.name, "url": url})
    return list(links.values())


async def adopt_upload(db, asset, filename) -> None:
    """A file the person put into a Tripo result cell by hand finishes the stopped run
    (called with the asset not yet saved). Does nothing for any other cell."""
    dest = await db.get(Node, asset.node_id)
    workflow = await db.get(Node, dest.created_by_node_id) if dest.created_by_node_id else None
    if not workflow or not (workflow.node_type or "").startswith(tripo_nodes.PREFIX):
        return
    jobs = [job for job in await undelivered(db, workflow.id) if job.node_id == dest.id]
    if not jobs:
        return
    for job in jobs:
        for rid, export in ((job.result or {}).get("exports") or {}).items():
            # Studio puts the export's task ID in the file name. Only then is this surely its
            # model, which the next Tripo step can use without importing the file back.
            if export.get("task_id") and export["task_id"] in (filename or ""):
                asset.meta = {**(asset.meta or {}), "tripo_id": rid, "tripo_job": str(job.id)}
    db.add(asset)
    await db.flush()
    for job in jobs:
        job.state = "done"
        job.detail = "Uploaded by hand"
        job.result = {**job.result, "asset_ids": [str(asset.id)]}
    for node in (workflow, dest):
        node.status = NodeStatus.done
        node.error = None
    await db.commit()
    for node in (workflow, dest):
        await ws_manager.broadcast(str(jobs[0].project_id), {"type": "node", "node_id": str(node.id), "status": "done"})
    chats = {job.chat_id for job in jobs if job.chat_id and job.chat_id != "000000000000"}
    await node_watch.notify_finished(str(workflow.id), "done", None, extra_chats=tuple(chats))


async def restart_download(db, job) -> None:
    """Download the finished files again: no new Studio task and no credits."""
    job.result = {**job.result, "files": [list(item) for item in ready_files(job)], "download_tries": 0}
    dest = await db.get(Node, job.node_id)
    maker = await db.get(Node, dest.created_by_node_id) if dest and dest.created_by_node_id else None
    if maker and (maker.node_type or "").startswith(tripo_nodes.PREFIX):
        # A separate "save this model" job finishes the workflow cell it fills, too.
        job.result = {**job.result, "workflow_id": str(maker.id)}
    job.state = "downloading"
    job.detail = "downloading"
    job.next_check = 0
    changed = []
    for node_id in (job.result.get("workflow_id"), job.node_id):
        node = await db.get(Node, uuid.UUID(str(node_id))) if node_id else None
        if node and node.status != NodeStatus.discarded:
            node.status = NodeStatus.running
            node.error = None
            changed.append(str(node.id))
    await db.commit()
    for node_id in changed:
        await ws_manager.broadcast(str(job.project_id), {"type": "node", "node_id": node_id, "status": "running"})


async def worker():
    """The deployment has one API process. A persisted intent survives loss of either client or server."""
    while True:
        try:
            async with execution_lock, async_session_maker() as db:
                job = await db.scalar(select(TripoDelivery).where(TripoDelivery.state.in_(ACTIVE),
                                      TripoDelivery.next_check <= time.time()).order_by(TripoDelivery.next_check).limit(1))
                if job:
                    jid = job.id
                    try:
                        await advance(db, job)
                        await sync_workflow(db, job)
                        job.next_check = time.time() + 12
                        await db.commit()
                    except Exception as exc:
                        await db.rollback()
                        job = await db.get(TripoDelivery, jid)
                        if isinstance(exc, DownloadFailed):
                            download_failed(job, exc)
                            await sync_workflow(db, job)
                            await db.commit()
                            continue
                        log.warning("Tripo job %s (%s, %s): %s: %s", jid, job.tool, job.state, type(exc).__name__, exc)
                        job.detail = str(exc) if isinstance(exc, ValueError) else f"{job.state}: {type(exc).__name__}"
                        if job.state == "queued" and isinstance(exc, ValueError):
                            job.state = "failed"
                            if job.budgeted:
                                await db.execute(update(TripoBudget).where(TripoBudget.chat_id == job.chat_id)
                                                 .values(spent=TripoBudget.spent-job.estimate))
                                job.budgeted = False
                        await sync_workflow(db, job)
                        job.next_check = time.time() + (6 if isinstance(exc, InputPending) else 30)
                        await db.commit()
                    continue
        except Exception as exc:
            log.warning("Studio delivery worker: %s", type(exc).__name__)
        await asyncio.sleep(2)


async def start_workflow(node_id, chat, intent, authenticated=None, *, confirmation=None):
    from app.worker.tasks import resolve_node_inputs
    async with async_session_maker() as db:
        node = await db.get(Node, node_id)
        if not node or node.kind != "workflow" or not (node.node_type or "").startswith(tripo_nodes.PREFIX):
            raise ValueError("Choose a Tripo workflow cell")
        op = node.node_type.removeprefix(tripo_nodes.PREFIX)
        slot_metadata = {}
        values = await resolve_node_inputs(db, node, {"fields":tripo_nodes.fields(op)}, by_reference=True, slot_metadata=slot_metadata)
        args = tripo_nodes.arguments(op, values)
    provider = tripo_nodes.provider_tool(op)
    if confirmation is not None and confirmation != cost(provider, args):
        raise ValueError("Studio estimate changed; review the price again")
    args["idempotency_key"] = intent
    return await enqueue(chat, provider, args, node_id, authenticated, workflow=op, confirmed=confirmation is not None,
                         inherited=node_metadata.merge(slot_metadata.values()))


execution_lock = asyncio.Lock()


async def cancel_workflow(db, node):
    async with execution_lock:
        dest_ids = select(Node.id).where(Node.created_by_node_id == node.id)
        job = await db.scalar(select(TripoDelivery).where(TripoDelivery.node_id.in_(dest_ids), TripoDelivery.state.in_(ACTIVE)))
        if not job:
            return
        if job.state == "submitting":
            raise ValueError("Studio is confirming submission. Try Stop again once its task ID appears.")
        if job.state in ("exporting", "downloading"):
            entries = list((job.result or {}).get("exports", {}).values())
            if any(entry.get("state") == "submitting" for entry in entries):
                raise ValueError("Studio is confirming export submission. Try Stop again once its task ID appears.")
            active = [entry["task_id"] for entry in entries if entry.get("state") == "polling" and entry.get("task_id")]
            if active:
                for task_id in active:
                    await call("cancel_model_task", {"task_id": task_id})
                job.detail = "Cancellation requested"
                job.next_check = 0
            else:
                job.state = "cancelled"
                job.detail = "Cancelled during export"
                await sync_workflow(db, job)
        elif job.task_id:
            await call("cancel_model_task", {"task_id":job.task_id})
            job.detail = "Cancellation requested"
            job.next_check = 0
        else:
            job.state = "cancelled"
            job.detail = "Cancelled before submission"
            if job.budgeted:
                await db.execute(update(TripoBudget).where(TripoBudget.chat_id == job.chat_id)
                                 .values(spent=TripoBudget.spent-job.estimate))
                job.budgeted = False
            await sync_workflow(db,job)
        await db.commit()
