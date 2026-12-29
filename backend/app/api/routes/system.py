import asyncio
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core import cloud_backup, proxmox_power, storage_gc, storage_migration
from app.core import asset_prefix, asset_response
from app.core.bridge import hub
from app.core.glb_dedup import deduplicate_glb_vertices
from app.core.storage import build_asset_url, get_storage
from app.api.routes.assets import to_asset_read
from app.db.base import get_db
from app.db.models import Asset, AssetKind, Project
from app.mcp.client import AGENT_ACTOR_HEADER
from app.schemas.schemas import AssetRead

router = APIRouter(prefix="/api/system", tags=["system"])


@router.get("/storage")
async def get_storage_info(db: AsyncSession = Depends(get_db)):
    settings = get_settings()
    stats = storage_migration.media_dir_stats()
    asset_count = (await db.execute(select(func.count()).select_from(Asset))).scalar_one()
    try:
        disk = storage_migration.disk_report(settings.media_dir)
    except OSError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "media_dir": settings.media_dir,
        "disk": disk,
        "size_bytes": stats["size_bytes"],
        "file_count": stats["file_count"],
        "asset_count": asset_count,
    }


@router.get("/storage/browse")
async def browse(path: str | None = None):
    try:
        return storage_migration.list_dirs(path)
    except (NotADirectoryError, FileNotFoundError, PermissionError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/storage/browse/mkdir")
async def mkdir(body: dict):
    path = body.get("path")
    if not path:
        raise HTTPException(400, "path is required")
    try:
        return storage_migration.make_dir(path)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/storage/migrate")
async def migrate(body: dict):
    new_path = body.get("new_path")
    if not new_path:
        raise HTTPException(400, "new_path is required")
    try:
        storage_migration.start_migration(new_path)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc
    await proxmox_power.power_manager.on_new_node_job("storage_migration", is_agent=False)
    return storage_migration.get_status()


@router.get("/storage/migrate/status")
async def migrate_status():
    return storage_migration.get_status()


@router.get("/storage/orphans")
async def get_orphans(db: AsyncSession = Depends(get_db)):
    return await storage_gc.scan_orphans(db)


@router.get("/storage/orphans/preview")
async def preview_orphan(request: Request, path: str):
    """Raw bytes for an orphan file that has no Asset row (and so no
    /api/assets/{id}/file URL) -- used as an <img src> in the orphan list,
    same ?token= auth fallback as that route (core/auth.py)."""
    try:
        file_path = storage_gc.preview_path(path)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not file_path.is_file():
        raise HTTPException(404, "File not found")
    # An orphan that still carries its prefix block already holds a thumbnail,
    # which is all this list needs -- no reason to send the 40 MB original.
    preview = asset_prefix.read_preview(file_path)
    if preview is not None:
        return Response(preview, media_type="image/webp")
    # storage_key files have no extension (storage.py::put_object), so the
    # Content-Type Starlette would otherwise guess from the filename is
    # always wrong -- pass the same header-sniffed mime type the scan result
    # already reported. Streamed past the prefix block, if any.
    return asset_response.stream_payload(
        request,
        file_path,
        asset_prefix.payload_offset(file_path),
        storage_gc.guess_mime_type(file_path),
        asset_response.payload_etag(path),
    )


@router.post("/storage/orphans/delete", status_code=204)
async def delete_orphan(body: dict, db: AsyncSession = Depends(get_db)):
    path = body.get("path")
    if not path:
        raise HTTPException(400, "path is required")
    try:
        await storage_gc.delete_orphan(db, path)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/storage/orphans/adopt", response_model=AssetRead)
async def adopt_orphan(body: dict, db: AsyncSession = Depends(get_db)):
    path = body.get("path")
    project_id = body.get("project_id")
    if not path or not project_id:
        raise HTTPException(400, "path and project_id are required")
    project = await db.get(Project, uuid.UUID(project_id))
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        asset = await storage_gc.adopt_orphan(db, path, project.id)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    read = to_asset_read(asset)
    return read


@router.post("/storage/dedup-meshes")
async def dedup_meshes(body: dict | None = None, db: AsyncSession = Depends(get_db)):
    """Deduplicate exact byte-identical vertices across existing GLB assets."""
    dry_run = bool(body.get("dry_run", True)) if body else True
    storage = get_storage()
    rows = (
        await db.execute(
            select(Asset).where(Asset.mime_type == "model/gltf-binary").order_by(Asset.created_at.asc())
        )
    ).scalars().all()

    items: list[dict] = []
    skipped = 0
    errors: list[dict] = []
    total_v_before = 0
    total_v_after = 0
    total_b_before = 0
    total_b_after = 0

    for asset in rows:
        try:
            raw = await asyncio.to_thread(storage.get_object, asset.storage_key)
        except FileNotFoundError as exc:
            errors.append({"id": str(asset.id), "name": asset.name, "error": str(exc)})
            continue
        new_data, info = await asyncio.to_thread(deduplicate_glb_vertices, raw)
        if not info.get("changed"):
            skipped += 1
            continue

        vb = int(info["vertices_before"])
        va = int(info["vertices_after"])
        bb = len(raw)
        ba = len(new_data)
        total_v_before += vb
        total_v_after += va
        total_b_before += bb
        total_b_after += ba
        items.append(
            {
                "id": str(asset.id),
                "name": asset.name,
                "vertices_before": vb,
                "vertices_after": va,
                "bytes_before": bb,
                "bytes_after": ba,
            }
        )

        if not dry_run:
            old_key = asset.storage_key
            prefix = old_key.rsplit("/", 1)[0] if "/" in old_key else "uploads"
            new_key = await storage.put_object(new_data, asset.mime_type, prefix=prefix, kind=AssetKind.mesh)
            asset.storage_key = new_key
            asset.meta = {**(asset.meta or {}), "dedup": {"vertices_before": vb, "vertices_after": va}}
            await db.commit()
            still_used = (
                await db.execute(select(func.count()).select_from(Asset).where(Asset.storage_key == old_key))
            ).scalar_one()
            if still_used == 0:
                await asyncio.to_thread(storage.delete_object, old_key)

    return {
        "dry_run": dry_run,
        "scanned": len(rows),
        "changed": len(items),
        "skipped": skipped,
        "errors": errors,
        "total_vertices_before": total_v_before,
        "total_vertices_after": total_v_after,
        "total_bytes_before": total_b_before,
        "total_bytes_after": total_b_after,
        "items": items,
    }


@router.get("/unowned-assets")
async def get_unowned_assets(db: AsyncSession = Depends(get_db)):
    return await storage_gc.scan_unowned_assets(db)


@router.post("/unowned-assets/delete", status_code=204)
async def delete_unowned_asset(body: dict, db: AsyncSession = Depends(get_db)):
    asset_id = body.get("asset_id")
    if not asset_id:
        raise HTTPException(400, "asset_id is required")
    try:
        await storage_gc.delete_unowned_asset(db, uuid.UUID(asset_id))
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/unowned-assets/adopt", response_model=AssetRead)
async def adopt_unowned_asset(body: dict, db: AsyncSession = Depends(get_db)):
    asset_id = body.get("asset_id")
    project_id = body.get("project_id")
    if not asset_id or not project_id:
        raise HTTPException(400, "asset_id and project_id are required")
    project = await db.get(Project, uuid.UUID(project_id))
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        asset = await storage_gc.adopt_unowned_asset(db, uuid.UUID(asset_id), project.id)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    read = to_asset_read(asset)
    return read


@router.post("/storage/dedup-meshes")
async def dedup_meshes(body: dict | None = None, db: AsyncSession = Depends(get_db)):
    """Deduplicate exact byte-identical vertices across existing GLB assets."""
    dry_run = bool(body.get("dry_run", True)) if body else True
    storage = get_storage()
    rows = (
        await db.execute(
            select(Asset).where(Asset.mime_type == "model/gltf-binary").order_by(Asset.created_at.asc())
        )
    ).scalars().all()

    items: list[dict] = []
    skipped = 0
    errors: list[dict] = []
    total_v_before = 0
    total_v_after = 0
    total_b_before = 0
    total_b_after = 0

    for asset in rows:
        try:
            raw = await asyncio.to_thread(storage.get_object, asset.storage_key)
        except FileNotFoundError as exc:
            errors.append({"id": str(asset.id), "name": asset.name, "error": str(exc)})
            continue
        new_data, info = await asyncio.to_thread(deduplicate_glb_vertices, raw)
        if not info.get("changed"):
            skipped += 1
            continue

        vb = int(info["vertices_before"])
        va = int(info["vertices_after"])
        bb = len(raw)
        ba = len(new_data)
        total_v_before += vb
        total_v_after += va
        total_b_before += bb
        total_b_after += ba
        items.append(
            {
                "id": str(asset.id),
                "name": asset.name,
                "vertices_before": vb,
                "vertices_after": va,
                "bytes_before": bb,
                "bytes_after": ba,
            }
        )

        if not dry_run:
            old_key = asset.storage_key
            prefix = old_key.rsplit("/", 1)[0] if "/" in old_key else "uploads"
            new_key = await storage.put_object(new_data, asset.mime_type, prefix=prefix, kind=AssetKind.mesh)
            asset.storage_key = new_key
            asset.meta = {**(asset.meta or {}), "dedup": {"vertices_before": vb, "vertices_after": va}}
            await db.commit()
            still_used = (
                await db.execute(select(func.count()).select_from(Asset).where(Asset.storage_key == old_key))
            ).scalar_one()
            if still_used == 0:
                await asyncio.to_thread(storage.delete_object, old_key)

    return {
        "dry_run": dry_run,
        "scanned": len(rows),
        "changed": len(items),
        "skipped": skipped,
        "errors": errors,
        "total_vertices_before": total_v_before,
        "total_vertices_after": total_v_after,
        "total_bytes_before": total_b_before,
        "total_bytes_after": total_b_after,
        "items": items,
    }


# ---------- Proxmox host power management ----------


class PowerConfigUpdate(BaseModel):
    url: str | None = None
    node: str | None = None
    token_id: str | None = None
    token_secret: str | None = None
    clear_token_secret: bool = False
    verify_ssl: bool | None = None
    delay_seconds: int | None = None


class PowerShutdownRequest(BaseModel):
    reason: str = Field(default="", max_length=300)
    delay_seconds: int | None = None
    immediate: bool = False
    chat_id: str | None = None


class PowerCancelRequest(BaseModel):
    reason: str = Field(default="", max_length=300)


def _is_agent(request: Request) -> bool:
    return (request.headers.get(AGENT_ACTOR_HEADER) or "").lower() == "agent"


def _power_overview(*, config=None, status=None) -> dict:
    return {
        "config": config or proxmox_power.get_config(),
        "status": status or proxmox_power.power_manager.get_status(),
        "pcs": [{"id": c.id, "device_id": c.device_id, "name": c.name}
                for c in hub.clients() if c.app == "pc" and "pc_control" in c.features],
    }


@router.get("/power")
async def get_power_status():
    return _power_overview()


@router.put("/power/config")
async def update_power_config(payload: PowerConfigUpdate, request: Request):
    if _is_agent(request):
        raise HTTPException(403, "Agents cannot modify Proxmox power configuration")
    try:
        cfg = proxmox_power.update_config(
            url=payload.url,
            node=payload.node,
            token_id=payload.token_id,
            token_secret=payload.token_secret,
            clear_token_secret=payload.clear_token_secret,
            verify_ssl=payload.verify_ssl,
            delay_seconds=payload.delay_seconds,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _power_overview(config=cfg)


@router.post("/power/test")
async def test_power_connection(request: Request):
    if _is_agent(request):
        raise HTTPException(403, "Agents cannot test Proxmox credentials directly")
    return await proxmox_power.test_connection()


@router.post("/power/shutdown")
async def schedule_power_shutdown(payload: PowerShutdownRequest, request: Request):
    is_agent = _is_agent(request)
    status = await proxmox_power.power_manager.schedule(
        reason=payload.reason,
        delay_seconds=payload.delay_seconds,
        requested_by="agent" if is_agent else "user",
        chat_id=payload.chat_id,
        immediate=payload.immediate,
    )
    return _power_overview(status=status)


@router.post("/power/cancel")
async def cancel_power_shutdown(request: Request, payload: PowerCancelRequest | None = None):
    is_agent = _is_agent(request)
    default_reason = "Cancelled by agent" if is_agent else "Cancelled by user"
    reason = payload.reason.strip() if payload and payload.reason.strip() else default_reason
    status = await proxmox_power.power_manager.cancel(reason=reason)
    return _power_overview(status=status)


# ---------- Cloud backup & 1-click restore (OneDrive + Google Drive) ----------


class CloudBackupConfigUpdate(BaseModel):
    enabled: bool | None = None
    folder: str | None = None
    keep: int | None = None
    schedule_day: int | None = None
    schedule_hour: int | None = None
    password: str | None = None
    clear_password: bool = False


class CloudProviderConnectRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=20000)
    client_id: str = Field(default="", max_length=500)
    client_secret: str = Field(default="", max_length=500)


class CloudBackupRunRequest(BaseModel):
    providers: list[str] | None = None


class CloudBackupRestoreRequest(BaseModel):
    provider: str
    filename: str
    password: str | None = None


@router.get("/cloud-backup")
async def get_cloud_backup():
    return cloud_backup.get_overview()


@router.put("/cloud-backup/config")
async def update_cloud_backup_config(payload: CloudBackupConfigUpdate, request: Request):
    if _is_agent(request):
        raise HTTPException(403, "Agents cannot modify cloud backup configuration")
    try:
        cloud_backup.update_config(
            enabled=payload.enabled,
            folder=payload.folder,
            keep=payload.keep,
            schedule_day=payload.schedule_day,
            schedule_hour=payload.schedule_hour,
            password=payload.password,
            clear_password=payload.clear_password,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return cloud_backup.get_overview()


@router.post("/cloud-backup/providers/{provider}/connect")
async def connect_cloud_provider(provider: str, payload: CloudProviderConnectRequest, request: Request):
    if _is_agent(request):
        raise HTTPException(403, "Agents cannot connect cloud backup providers")
    try:
        return await cloud_backup.connect_provider(
            provider,
            payload.token,
            client_id=payload.client_id,
            client_secret=payload.client_secret,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/cloud-backup/providers/{provider}")
async def disconnect_cloud_provider(provider: str, request: Request):
    if _is_agent(request):
        raise HTTPException(403, "Agents cannot disconnect cloud backup providers")
    return cloud_backup.disconnect_provider(provider)


@router.post("/cloud-backup/refresh")
async def refresh_cloud_backup(request: Request):
    if _is_agent(request):
        raise HTTPException(403, "Agents cannot refresh cloud backups")
    return await cloud_backup.refresh_providers()


@router.post("/cloud-backup/run")
async def run_cloud_backup(request: Request, payload: CloudBackupRunRequest | None = None):
    if _is_agent(request):
        raise HTTPException(403, "Agents cannot trigger cloud backups")
    return await cloud_backup.start_backup(
        providers=payload.providers if payload else None,
        trigger="manual",
    )


@router.post("/cloud-backup/restore")
async def restore_cloud_backup(payload: CloudBackupRestoreRequest, request: Request):
    if _is_agent(request):
        raise HTTPException(403, "Agents cannot trigger cloud restores")
    return await cloud_backup.start_restore(
        provider=payload.provider,
        filename=payload.filename,
        password=payload.password,
    )


@router.post("/cloud-backup/cancel")
async def cancel_cloud_backup(request: Request):
    if _is_agent(request):
        raise HTTPException(403, "Agents cannot cancel cloud backups")
    return cloud_backup.cancel_operation()
