import math
import asyncio
import mimetypes
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import asset_response
from app.core.asset_preview import fit_rendition, svg_preview
from app.core.mesh_view import MESH_FORMAT_BY_MIME, converts_via_blender, mesh_view_info, mesh_view_path, view_counts, warm
from app.core.blend_file import BLEND_MIME
from app.core.storage import build_asset_url, build_fit_url, build_preview_url, build_view_url, get_storage
from app.db.base import get_db
from app.db.models import Asset, AssetKind, Dashboard, Node, NodeKind, NodeStatus, Track
from app.mcp.client import AGENT_ACTOR_HEADER
from app.schemas.schemas import AssetFrontUpdate, AssetMoveUpdate, AssetNameUpdate, AssetRead, AssetSelectUpdate
from app.core.upload_type import resolve_upload

router = APIRouter(prefix="/api/assets", tags=["assets"])


class ProjectionPreview(BaseModel):
    camera: dict | None = None
    hidden: list[tuple[int,int]] = Field(default_factory=list)
    aspect: float = Field(default=1, ge=1/256, le=256)
    channel: str = "shaded"


@router.post("/{asset_id}/projection-preview")
async def projection_preview(asset_id: uuid.UUID, body: ProjectionPreview, db: AsyncSession = Depends(get_db)):
    from app.core.mesh_view import projection_mesh_bytes
    from app.core.projection_nodes import preview
    asset = await db.get(Asset,asset_id)
    if asset is None:
        raise HTTPException(404, "Mesh not found")
    try:
        data = await projection_mesh_bytes(asset)
        return await asyncio.to_thread(preview,data,body.camera,body.hidden,body.aspect,body.channel)
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from exc


def to_asset_read(asset: Asset) -> AssetRead:
    """The one place an Asset becomes an AssetRead. Every route that returns one
    goes through here -- the url/preview_url/dimension fields were previously
    re-derived at eight call sites, which is exactly how `list_node_outputs` and
    `isPickable` drifted apart over the asset kinds (see core/asset_types.py)."""
    item = AssetRead.model_validate(asset)
    item.url = build_asset_url(asset.id)
    item.preview_url = build_preview_url(asset.id)
    item.fit_url = build_fit_url(asset.id)
    # Dimensions come off the prefix block rather than out of the loaded <img>:
    # naturalWidth stops being the original's size the moment that <img> points
    # at a 384x384 preview.
    size = get_storage().dimensions(asset.storage_key)
    if size:
        item.width, item.height = size
    # == not `is`: the column is a plain String, so a row comes back as a str,
    # which is never the enum member itself.
    if asset.kind == AssetKind.mesh:
        storage = get_storage()
        counts = storage.mesh_counts(asset.storage_key)
        if not counts and converts_via_blender(asset.mime_type):
            # No counts of its own: take them off the converted rendition, and
            # start building it now if it isn't there yet.
            counts = view_counts(asset.storage_key)
            if not counts:
                warm(asset.storage_key, lambda: storage.get_object(asset.storage_key), asset.mime_type)
        if counts:
            # 0 vertices = unknown (an STL has no shared vertices to count).
            item.vertex_count, item.triangle_count = (counts[0] or None), counts[1]
        item.front_orbit = (asset.meta or {}).get("front_orbit")
        item.mesh_format = MESH_FORMAT_BY_MIME.get(asset.mime_type, "glb")
        if item.mesh_format != "glb":
            item.view_url = build_view_url(asset.id)
    elif asset.kind == AssetKind.video:
        vmeta = get_storage().video_meta(asset.storage_key)
        if vmeta:
            item.duration_ms = vmeta.get("duration_ms")
            fps = vmeta.get("fps")
            if fps and fps > 0:
                item.fps = round(float(fps), 3)
        if not item.fps and asset.meta:
            meta_dict = asset.meta.get("metadata") if isinstance(asset.meta.get("metadata"), dict) else asset.meta
            meta_fps = meta_dict.get("fps") or meta_dict.get("frame_rate")
            if meta_fps:
                try:
                    item.fps = round(float(meta_fps), 3)
                except (ValueError, TypeError):
                    pass
            if not item.duration_ms and meta_dict.get("duration"):
                try:
                    item.duration_ms = int(round(float(meta_dict["duration"]) * 1000))
                except (ValueError, TypeError):
                    pass
    return item


def upload_name(filename: str | None) -> str | None:
    """An uploaded file's own name, minus any directory and extension -- what an
    upload starts out named (a generated asset starts with none)."""
    base = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = base.rsplit(".", 1)[0] if "." in base.lstrip(".") else base
    return clean_name(stem)


def clean_name(name: str | None) -> str | None:
    """A name fit for a filename stem: no path separators or control
    characters, trimmed, at most 255 chars; blank means no name."""
    if name is None:
        return None
    cleaned = "".join(" " if ch in "/\\" or ord(ch) < 32 else ch for ch in name).strip()
    return cleaned[:255] or None


def _extension(asset: Asset) -> str:
    if asset.kind == AssetKind.mesh:
        return "." + MESH_FORMAT_BY_MIME.get(asset.mime_type, "glb")
    if asset.mime_type == BLEND_MIME:
        return ".blend"
    ext = mimetypes.guess_extension(asset.mime_type.split(";")[0].strip()) or ""
    return {".jpe": ".jpg", ".jpeg": ".jpg"}.get(ext, ext)


def asset_download_name(asset: Asset, container_name: str | None = None) -> str:
    """One filename for both the chat attachment card and the download, in this
    order: the name of a dashboard whose result this asset is, the asset's own
    name, then an automatic one (the generator's own filename if it reported
    one, else kind + creation time)."""
    stem = clean_name(container_name) or clean_name(asset.name)
    if stem:
        return f"{stem}{_extension(asset)}"
    original = (asset.meta or {}).get("filename")
    if isinstance(original, str):
        name = original.replace("\\", "/").rsplit("/", 1)[-1][:255]
        if name.strip():
            return name
    stamp = asset.created_at.strftime("%Y-%m-%d_%H-%M-%S") if asset.created_at else str(asset.id)[:8]
    kind = getattr(asset.kind, "value", asset.kind)
    return f"{kind}_{stamp}{_extension(asset)}"


async def result_of_dashboard(db: AsyncSession, asset_id: uuid.UUID) -> Dashboard | None:
    """A dashboard whose marked result this asset is, preferring a named one."""
    rows = (await db.execute(select(Dashboard).where(Dashboard.result_asset_id == asset_id))).scalars().all()
    return next((d for d in rows if clean_name(d.name)), rows[0] if rows else None)


async def resolve_download_name(db: AsyncSession, asset: Asset) -> str:
    dashboard = await result_of_dashboard(db, asset.id)
    return asset_download_name(asset, dashboard.name if dashboard else None)


@router.post("/upload", response_model=AssetRead, status_code=201)
async def upload_asset(file: UploadFile, db: AsyncSession = Depends(get_db)):
    data = await file.read()
    mime_type, kind = resolve_upload(data, file.content_type)
    storage = get_storage()
    key = await storage.put_object(data, mime_type, prefix="uploads", kind=kind)
    asset = Asset(node_id=None, storage_key=key, mime_type=mime_type, kind=kind, selected=False, meta={}, name=upload_name(file.filename))
    db.add(asset)
    await db.commit()
    await db.refresh(asset)
    return to_asset_read(asset)


@router.get("/{asset_id}", response_model=AssetRead)
async def get_asset(asset_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    asset = await db.get(Asset, asset_id)
    if not asset:
        raise HTTPException(404, "Asset not found")
    return to_asset_read(asset)


@router.get("/{asset_id}/file")
async def get_asset_file(request: Request, asset_id: uuid.UUID, db: AsyncSession = Depends(get_db), download: bool = False):
    """Serves the raw bytes -- this is what <img src>/<model-viewer src> point at.
    Auth is the normal shared-token check, just via ?token= since browsers don't
    attach a custom Authorization header for these requests (see app/core/auth.py,
    which already falls back to the query param when there's no header).

    Streams from `payload_offset` onward: the file on disk carries a 64 KiB
    prefix block, and nobody outside core/storage.py should ever see it. See
    core/asset_response.py for why the caching had to be re-implemented rather
    than inherited from FileResponse."""
    asset = await db.get(Asset, asset_id)
    if not asset:
        raise HTTPException(404, "Asset not found")
    storage = get_storage()
    path = storage.path_of(asset.storage_key)
    if not path.is_file():
        raise HTTPException(404, "Asset file missing")
    response = asset_response.stream_payload(
        request,
        path,
        storage.payload_offset(asset.storage_key),
        asset.mime_type,
        asset_response.payload_etag(asset.storage_key),
    )
    if download:
        response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(await resolve_download_name(db, asset), safe='')}"
    return response


async def _mesh_asset(db: AsyncSession, asset_id: uuid.UUID) -> Asset:
    asset = await db.get(Asset, asset_id)
    if not asset or asset.kind != AssetKind.mesh:
        raise HTTPException(404, "Mesh not found")
    if not get_storage().path_of(asset.storage_key).is_file():
        raise HTTPException(404, "Asset file missing")
    return asset


@router.get("/{asset_id}/view")
async def get_asset_view(request: Request, asset_id: uuid.UUID, in_place: bool = False,
                         db: AsyncSession = Depends(get_db)):
    """A mesh as a GLB, for the 3D viewer. The stored original is untouched
    (download and nodes keep getting it); a non-GLB format is converted once
    and the result cached on disk (core/mesh_view.py). `in_place=true` is an
    animated FBX with its root motion taken out."""
    asset = await _mesh_asset(db, asset_id)
    storage = get_storage()
    if MESH_FORMAT_BY_MIME.get(asset.mime_type, "glb") == "glb":
        return asset_response.stream_payload(
            request, storage.path_of(asset.storage_key), storage.payload_offset(asset.storage_key), asset.mime_type,
            asset_response.payload_etag(asset.storage_key))
    try:
        view = await mesh_view_path(asset.storage_key, lambda: storage.get_object(asset.storage_key),
                                    asset.mime_type, in_place)
    except ValueError as exc:
        raise HTTPException(422, f"Can't show this mesh: {exc}")
    return asset_response.stream_payload(
        request, view, 0, "model/gltf-binary",
        asset_response.payload_etag(asset.storage_key + ("#view-in-place" if in_place else "#view")))


@router.get("/{asset_id}/view-info")
async def get_asset_view_info(asset_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """What converting the mesh learned about it: for an FBX its animation clips
    (name, frames, seconds, root_motion), bone count, whether it has a mesh of
    its own (else the viewer shows a stick skeleton) and whether any clip moves
    the root. Empty for a format with nothing to report. Converts on first call."""
    asset = await _mesh_asset(db, asset_id)
    storage = get_storage()
    try:
        info = await mesh_view_info(asset.storage_key, lambda: storage.get_object(asset.storage_key), asset.mime_type,
                                    (storage.path_of(asset.storage_key), storage.payload_offset(asset.storage_key)))
    except ValueError as exc:
        raise HTTPException(422, f"Can't read this mesh: {exc}")
    return info or {}


@router.get("/{asset_id}/preview")
async def get_asset_preview(request: Request, asset_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """The 384x384 WebP out of the asset's prefix block -- what the grid's cells
    and the reference picker point at instead of a 40 MB, 33-megapixel original
    that they render at 118 CSS px.

    Anything with no preview -- a picture already smaller than one, a mesh, a
    file we can't decode -- falls back to the original, so an <img> pointed here
    always gets something renderable."""
    asset = await db.get(Asset, asset_id)
    if not asset:
        raise HTTPException(404, "Asset not found")
    storage = get_storage()
    path = storage.path_of(asset.storage_key)
    if not path.is_file():
        raise HTTPException(404, "Asset file missing")

    preview = storage.read_preview(asset.storage_key)
    if preview is None and "svg" in asset.mime_type:
        # No prefix preview for a vector; cut one from its cached raster instead
        # of handing a grid cell the whole SVG to redraw (asset_preview.py).
        preview = await svg_preview(asset.storage_key, lambda: storage.get_object(asset.storage_key))
    if preview is None:
        return asset_response.stream_payload(
            request,
            path,
            storage.payload_offset(asset.storage_key),
            asset.mime_type,
            asset_response.payload_etag(asset.storage_key),
        )

    etag = asset_response.bytes_etag(preview)
    headers = {"Cache-Control": asset_response.REVALIDATE_CACHE, "ETag": etag}
    if etag in {tag.strip() for tag in request.headers.get("if-none-match", "").split(",")}:
        return Response(status_code=304, headers=headers)
    return Response(preview, media_type="image/webp", headers=headers)


@router.get("/{asset_id}/fit")
async def get_asset_fit(request: Request, asset_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """The whole picture, uncropped, scaled to fit a page (asset_preview.FIT_EDGE)
    -- for the design doc, where /preview's centre square cut a 16:9 chart down
    to its middle. Falls back to the original like /preview does."""
    asset = await db.get(Asset, asset_id)
    if not asset:
        raise HTTPException(404, "Asset not found")
    storage = get_storage()
    path = storage.path_of(asset.storage_key)
    if not path.is_file():
        raise HTTPException(404, "Asset file missing")

    # Same content for the same stored file, so the ETag can be derived from the
    # key without rendering anything -- a revalidation costs no decode.
    etag = asset_response.payload_etag(asset.storage_key + "#fit")
    headers = {"Cache-Control": asset_response.REVALIDATE_CACHE, "ETag": etag}
    if etag in {tag.strip() for tag in request.headers.get("if-none-match", "").split(",")}:
        return Response(status_code=304, headers=headers)

    fitted = None
    if asset.kind in (AssetKind.image, AssetKind.mask):
        fitted = await fit_rendition(asset.storage_key, lambda: storage.get_object(asset.storage_key))
    if fitted is None:
        return asset_response.stream_payload(
            request,
            path,
            storage.payload_offset(asset.storage_key),
            asset.mime_type,
            asset_response.payload_etag(asset.storage_key),
        )
    return Response(fitted, media_type="image/webp", headers=headers)


@router.delete("/{asset_id}", status_code=204)
async def delete_asset(asset_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Per-image reject in a multi-variant candidates cell (NodeCell.tsx forces
    the user to either spawn or discard each candidate) -- distinct from
    discard_node, which discards a whole cell rather than one image in it."""
    asset = await db.get(Asset, asset_id)
    if not asset:
        raise HTTPException(404, "Asset not found")
    storage = get_storage()
    storage.delete_object(asset.storage_key)
    await db.delete(asset)
    await db.commit()


@router.patch("/{asset_id}/select", response_model=AssetRead)
async def select_asset(asset_id: uuid.UUID, payload: AssetSelectUpdate, db: AsyncSession = Depends(get_db)):
    asset = await db.get(Asset, asset_id)
    if not asset:
        raise HTTPException(404, "Asset not found")
    asset.selected = payload.selected
    await db.commit()
    await db.refresh(asset)
    return to_asset_read(asset)


async def _set_name(db: AsyncSession, request: Request, asset: Asset, name: str | None) -> AssetRead:
    """The naming rules every route that names an asset goes through: not a
    dashboard's marked result (it downloads under the dashboard's own name, so
    rename the dashboard), and an agent may only name an asset that has no
    name yet -- renaming or clearing a name is left to the person."""
    dashboard = await result_of_dashboard(db, asset.id)
    if dashboard is not None:
        raise HTTPException(409, f"This asset is the result of dashboard {dashboard.id} and is named after it; rename the dashboard instead")
    # Older Studio deliveries put the provider UUID in the display-name field.
    # Allow an agent to replace that exact placeholder with a real name once.
    rid = (asset.meta or {}).get("tripo_id")
    placeholder = bool(rid and asset.name == f"Tripo-{rid}" and clean_name(name))
    if request.headers.get(AGENT_ACTOR_HEADER) == "agent" and asset.name and not placeholder:
        raise HTTPException(409, f"Asset already has a name ({asset.name!r}); only the person can change it")
    asset.name = clean_name(name)
    await db.commit()
    await db.refresh(asset)
    return to_asset_read(asset)


@router.patch("/{asset_id}/name", response_model=AssetRead)
async def rename_asset(asset_id: uuid.UUID, payload: AssetNameUpdate, request: Request, db: AsyncSession = Depends(get_db)):
    """Name an asset (blank clears it); see _set_name for who may."""
    asset = await db.get(Asset, asset_id)
    if not asset:
        raise HTTPException(404, "Asset not found")
    return await _set_name(db, request, asset, payload.name)


@router.patch("/{asset_id}/front", response_model=AssetRead)
async def set_mesh_front(asset_id: uuid.UUID, payload: AssetFrontUpdate, db: AsyncSession = Depends(get_db)):
    """Remember which view of a mesh is its front (null resets). Lives in meta:
    it is a property of the model, and STL has no front of its own to go by."""
    asset = await db.get(Asset, asset_id)
    if not asset:
        raise HTTPException(404, "Asset not found")
    if asset.kind != AssetKind.mesh:
        raise HTTPException(400, "Only a mesh has a front")
    orbit = payload.orbit
    if orbit is not None and (len(orbit) != 3 or not all(math.isfinite(v) for v in orbit) or orbit[2] <= 0):
        raise HTTPException(422, "orbit must be [theta, phi, radius] with a positive radius")
    meta = dict(asset.meta or {})  # a new dict, or the JSON column isn't seen as changed
    if orbit is None:
        meta.pop("front_orbit", None)
    else:
        meta["front_orbit"] = orbit
    asset.meta = meta
    await db.commit()
    await db.refresh(asset)
    return to_asset_read(asset)


@router.get("/{asset_id}/container-name")
async def container_name_suggestion(asset_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """A name for this asset taken from the dashboard its cell sits in,
    numbered to stay unique there: "<dashboard> 2", "<dashboard> 3", ... --
    only a suggestion (the rename dialog's "container name" button puts it in
    the field for the person to edit); nothing is saved. The bare name is never
    suggested, since the dashboard's own result downloads under it. An asset
    already named "<dashboard> N" gets its own N back. {"name": null} when the
    cell isn't in a named sub-dashboard."""
    asset = await db.get(Asset, asset_id)
    if not asset:
        raise HTTPException(404, "Asset not found")
    node = await db.get(Node, asset.node_id) if asset.node_id else None
    track = await db.get(Track, node.track_id) if node else None
    dashboard = await db.get(Dashboard, track.dashboard_id) if track and track.dashboard_id else None
    base = clean_name(dashboard.name) if dashboard else None
    if not base:
        return {"name": None}
    taken = set(
        (
            await db.execute(
                select(Asset.name)
                .join(Node, Asset.node_id == Node.id)
                .join(Track, Node.track_id == Track.id)
                .where(Track.dashboard_id == dashboard.id, Asset.id != asset.id, Asset.name.is_not(None))
            )
        ).scalars()
    )
    own = asset.name or ""
    if own.startswith(base + " ") and own[len(base) + 1:].isdigit() and own not in taken:
        return {"name": own}
    n = 2
    while f"{base} {n}" in taken:
        n += 1
    return {"name": f"{base} {n}"}


@router.post("/{asset_id}/move", response_model=AssetRead)
async def move_asset(asset_id: uuid.UUID, payload: AssetMoveUpdate, db: AsyncSession = Depends(get_db)):
    """Re-parents a generated variant onto its own dedicated asset-kind node --
    used when the user picks one output to branch into a new track (Grid.tsx's
    onSpawnTrack): the picked image should look exactly like a manually
    uploaded asset cell (one image, done), and disappear from the original
    multi-variant node's candidates grid rather than just being flagged."""
    asset = await db.get(Asset, asset_id)
    if not asset:
        raise HTTPException(404, "Asset not found")
    target = await db.get(Node, payload.node_id)
    if not target:
        raise HTTPException(404, "Target node not found")
    if target.kind != NodeKind.asset:
        raise HTTPException(400, "Can only move an asset onto an asset-kind node")

    asset.node_id = target.id
    asset.selected = True
    target.status = NodeStatus.done
    target.error = None
    await db.commit()
    await db.refresh(asset)
    return to_asset_read(asset)
