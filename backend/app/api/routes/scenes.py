"""Live Blender scenes -- REST surface over core/blender_scene.py.

The MCP tools (mcp/tools.py scene_*) and the "Scenes" page both go through
here. A scene's files are not in the database or the media dir: see the
manager's docstring. The one thing that crosses over is export, which makes an
ordinary library Asset (node_id None, like an upload) -- that is the only way
a result leaves a scene, and the asset then lives and dies like any other.
"""
import asyncio
import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.assets import to_asset_read
from app.api.routes.storage import store_blend
from app.config import get_settings
from app.core.blender import find_blender_binary
from app.core.blender_scene import SCENE_GUIDE, SceneError, SceneInput, scene_manager
from app.core.storage import get_storage
from app.core.upload_type import resolve_upload
from app.db.base import get_db
from app.db.models import Asset, Project
from app.mcp.client import AGENT_ACTOR_HEADER
from app.schemas.schemas import AssetRead

router = APIRouter(prefix="/api/scenes", tags=["scenes"])


class SceneCreate(BaseModel):
    asset_ids: list[uuid.UUID] = Field(min_length=1, max_length=8)
    name: str | None = None
    owner: str | None = None
    # None = the server's default (simplify inputs denser than ~1M triangles);
    # 0 = never simplify; N = simplify anything over N triangles.
    max_tris: int | None = Field(default=None, ge=0)


class SceneRun(BaseModel):
    code: str
    timeout_s: float = 120


class SceneRender(BaseModel):
    views: list[str | list[float]] = Field(default_factory=lambda: ["front"])
    frames: list[int] | None = None
    engine: str = "workbench"
    size: int = 512
    focus: str | None = None


class ScenePose(BaseModel):
    focus: str | None = None
    frames: list[int] | None = None
    contacts: bool = True


class SceneSaveToStorage(BaseModel):
    project_id: uuid.UUID
    name: str | None = None


class SceneExport(BaseModel):
    format: str = "glb"
    name: str | None = None


def _raise(exc: SceneError):
    raise HTTPException(exc.status, str(exc)) from exc


def _decorate(summary: dict, request: Request) -> dict:
    """Picture URLs for the Scenes page. `<img>` can't send an Authorization
    header, so (as for assets) the token rides in the query string -- which is
    why an MCP agent's calls don't get them: it has no use for a URL and
    shouldn't have the token in its context. `v` busts the browser cache when
    a render overwrites the file."""
    if request.headers.get(AGENT_ACTOR_HEADER) == "agent" or not summary.get("has_preview"):
        return summary
    base = f"/api/scenes/{summary['id']}"
    tail = f"?token={get_settings().api_token}&v={int(summary['last_activity'] * 1000)}"
    return {**summary, "preview_url": f"{base}/preview{tail}", "render_url": f"{base}/render{tail}"}


@router.get("/guide")
async def scene_guide() -> dict:
    return {"guide": SCENE_GUIDE}


@router.get("")
async def list_scenes(request: Request) -> dict:
    listing = await scene_manager.list_scenes()
    # `available` is how the page decides whether to show the Scenes tab at all:
    # with no Blender on the box there is nothing to list (same rule as the
    # Blender node type, which isn't registered without it).
    return {**listing, "available": find_blender_binary() is not None,
            "scenes": [_decorate(sc, request) for sc in listing["scenes"]]}


@router.post("", status_code=201)
async def create_scene(body: SceneCreate, request: Request, db: AsyncSession = Depends(get_db)) -> dict:
    storage = get_storage()
    inputs: list[SceneInput] = []
    for asset_id in body.asset_ids:
        asset = await db.get(Asset, asset_id)
        if asset is None:
            raise HTTPException(404, f"asset {asset_id} not found")
        try:
            data = await asyncio.to_thread(storage.get_object, asset.storage_key)
        except OSError:
            raise HTTPException(404, f"asset {asset_id}: its file is missing from storage") from None
        inputs.append(SceneInput(asset_id=str(asset.id), kind=str(getattr(asset.kind, "value", asset.kind)),
                                 mime=asset.mime_type, data=data))
    try:
        return _decorate(await scene_manager.create(inputs, name=body.name, owner=body.owner, max_tris=body.max_tris), request)
    except SceneError as exc:
        _raise(exc)


@router.get("/{scene_id}")
async def get_scene(scene_id: str, request: Request) -> dict:
    try:
        return _decorate(await scene_manager.summary(scene_id), request)
    except SceneError as exc:
        _raise(exc)


@router.get("/{scene_id}/info")
async def scene_info(scene_id: str, request: Request) -> dict:
    try:
        info = await scene_manager.info(scene_id)
        return {**info, "scene": _decorate(info["scene"], request)}
    except SceneError as exc:
        _raise(exc)


@router.post("/{scene_id}/run")
async def run_in_scene(scene_id: str, body: SceneRun) -> dict:
    try:
        return await scene_manager.run(scene_id, body.code, body.timeout_s)
    except SceneError as exc:
        _raise(exc)


@router.post("/{scene_id}/render")
async def render_scene(scene_id: str, body: SceneRender) -> dict:
    try:
        return await scene_manager.render(scene_id, body.views, body.frames, body.engine, body.size, body.focus)
    except SceneError as exc:
        _raise(exc)


@router.post("/{scene_id}/pose")
async def scene_pose(scene_id: str, body: ScenePose) -> dict:
    """The rig's pose read back in words and centimetres (pose_report in the scene)."""
    try:
        return await scene_manager.pose(scene_id, body.focus, body.frames, body.contacts)
    except SceneError as exc:
        _raise(exc)


@router.get("/{scene_id}/render")
async def latest_render(scene_id: str) -> FileResponse:
    """The picture the last render call produced (a contact sheet if it was several)."""
    try:
        return FileResponse(scene_manager.render_path(scene_id), media_type="image/png", headers={"Cache-Control": "no-cache"})
    except SceneError as exc:
        _raise(exc)


@router.get("/{scene_id}/preview")
async def scene_preview(scene_id: str) -> FileResponse:
    """Small thumbnail of the latest render, for the Scenes list."""
    try:
        return FileResponse(scene_manager.render_path(scene_id, thumb=True), media_type="image/png",
                            headers={"Cache-Control": "no-cache"})
    except SceneError as exc:
        _raise(exc)


@router.post("/{scene_id}/export", response_model=AssetRead, status_code=201)
async def export_scene(scene_id: str, body: SceneExport, db: AsyncSession = Depends(get_db)):
    try:
        data, mime, ext = await scene_manager.export(scene_id, body.format)
        summary = await scene_manager.summary(scene_id)
    except SceneError as exc:
        _raise(exc)
    mime_type, kind = resolve_upload(data, mime)
    key = await get_storage().put_object(data, mime_type, prefix="uploads", kind=kind)
    filename = f"{(body.name or summary['name'] or 'scene').strip()[:80]}.{ext}"
    asset = Asset(node_id=None, storage_key=key, mime_type=mime_type, kind=kind, selected=False,
                  meta={"filename": filename, "source": "blender_scene", "scene_id": scene_id})
    db.add(asset)
    await db.commit()
    await db.refresh(asset)
    return to_asset_read(asset)


@router.get("/{scene_id}/view")
async def scene_view(scene_id: str, az: float = 0.0, el: float = 15.0, zoom: float = 1.0,
                     select: str = "", only: bool = False, size: int = 512, frame: int | None = None,
                     hair: float = Query(0.1, ge=0, le=1), fast: bool = False, textures: bool = True,
                     anim: str = "", tx: float | None = None, ty: float | None = None, tz: float | None = None,
                     dist: float | None = Query(None, gt=0)) -> Response:
    """One orbit-camera picture (JPEG) -- the viewport on the Scenes page, usable
    straight as an <img src> (token in the query like every picture URL).
    `select` = comma-separated object names to frame and highlight. `tx,ty,tz` + `dist` = a free camera looking at that world point from that far (it ignores how big the
    content is, so an animation does not make it jump; otherwise the content is framed and `zoom` applies);
    `anim` = JSON {armature: action} to show for this picture only; `hair` = share of hair
    strands drawn (0..1): 0.1 is a light stand-in, 1 the real groom (minutes for a heavy one)."""
    names = [n for n in select.split(",") if n]
    try:
        actions = json.loads(anim) if anim else {}
        if not isinstance(actions, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(400, 'anim must be a JSON object {"armature": "action"}') from None
    try:
        data = await scene_manager.view(scene_id, az, el, zoom, names, only, size, frame, hair, fast, textures, actions,
                                       [tx, ty, tz] if None not in (tx, ty, tz) and dist else None, dist)
    except SceneError as exc:
        _raise(exc)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/{scene_id}/frame")
async def scene_frame(scene_id: str, select: str = "", anim: str = "", frames: str = "") -> dict:
    """Where a free camera should look: the picked objects' bounding box united over `frames` (comma-separated;
    none = the scene's current frame), with `anim` ({armature: action} JSON) applied. -> {center, radius, dist, min, max}."""
    try:
        actions = json.loads(anim) if anim else {}
        picks = [int(f) for f in frames.split(",") if f.strip()][:12]
        if not isinstance(actions, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(400, "anim must be a JSON object, frames a comma-separated list of integers") from None
    try:
        return await scene_manager.frame_info(scene_id, [n for n in select.split(",") if n], actions, picks)
    except SceneError as exc:
        _raise(exc)


@router.get("/{scene_id}/animations")
async def scene_animations(scene_id: str, select: str = "") -> list:
    """The animations that fit the armatures deforming the picked objects (no pick = every armature)."""
    try:
        return await scene_manager.animations(scene_id, [n for n in select.split(",") if n])
    except SceneError as exc:
        _raise(exc)


@router.post("/{scene_id}/save-to-storage", response_model=AssetRead, status_code=201)
async def save_scene_to_storage(scene_id: str, body: SceneSaveToStorage, request: Request, db: AsyncSession = Depends(get_db)):
    """The whole scene as a .blend into the project's Storage -- the way a scene's
    work is kept (a scene itself is disposable). Saved by an agent, the file
    carries `meta.agent_saved`, a mark the person can clear on the Storage page."""
    if not await db.get(Project, body.project_id):
        raise HTTPException(404, "Project not found")
    try:
        data, _mime, _ext = await scene_manager.export(scene_id, "blend")
        summary = await scene_manager.summary(scene_id)
    except SceneError as exc:
        _raise(exc)
    by_agent = request.headers.get(AGENT_ACTOR_HEADER) == "agent"
    name = (body.name or summary["name"] or "scene").strip()[:80]
    asset = await store_blend(db, body.project_id, data, f"{name}.blend",
                              {"scene_id": scene_id, **({"agent_saved": True} if by_agent else {})})
    return to_asset_read(asset)


@router.post("/{scene_id}/close")
async def close_scene(scene_id: str, request: Request) -> dict:
    """Stop the Blender process (frees its memory) but keep the checkpoint."""
    try:
        return _decorate(await scene_manager.close(scene_id), request)
    except SceneError as exc:
        _raise(exc)


@router.delete("/{scene_id}", status_code=204)
async def destroy_scene(scene_id: str) -> None:
    try:
        await scene_manager.destroy(scene_id)
    except SceneError as exc:
        _raise(exc)
