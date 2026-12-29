"""Unreal / Blender bridge routes (core/bridge.py has the why).

Two audiences, two credentials:

Plugin-facing, `/api/bridge/device/*` -- the http auth middleware lets these
through and each route checks a *device key* itself (`_device`); the site's
API_TOKEN is never accepted or needed here:
- `POST /device/pair`, `POST /device/pair/{id}/poll`  ask to pair, wait for approval (no key yet)
- `WS   /device/ws`               the live connection
- `GET  /device/me`               this device's name and key expiry
- `GET  /device/targets`          projects + their graphs, for the plugin's picker
- `POST /device/upload`           a file from the app -> project library (+ optional ref cell)
- `GET  /device/assets/{id}/file` download an asset that was sent to this device
- `*    /device/agent/...`        the PC companion only: its turns, files and tasks

Page-facing (API_TOKEN, like the rest of /api): pairing approvals, the device
list (revoke), who is connected, send an asset, plugin downloads.
"""
import asyncio
import io
import json
import logging
import re
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.agent_chats import AgentMediaAttach, _call, _self_check, ask_person, attach_media
from app.api.routes.assets import get_asset_file, resolve_download_name, to_asset_read, upload_asset, upload_name
from app.api.routes.boards import create_library_asset
from app.core import asset_response
from app.core.abc_convert import ABC_MIME
from app.core.auth import _extract_token, check_ws_auth
from app.core.bridge import APPS, DEVICE_KEY_LIFETIME, BridgeError, PairingError, hash_key, hub, new_device_key, pairing
from app.core.glb_dedup import deduplicate_glb_vertices
from app.core.glb_patch import add_material_textures
from app.core.grid_scope import scope_start_kind
from app.core.groom_convert import GROOM_MIME
from app.core.mesh_view import groom_ue_abc_path
from app.core.storage import get_storage
from app.core.ue_groom_abc import is_ue_groom_binary, ue_groom_to_abc
from app.db.base import async_session_maker, get_db
from app.core.upload_type import resolve_upload
from app.db.models import Asset, BridgeDevice, Dashboard, Node, NodeKind, NodeStatus, Project, Track
from app.mcp.client import AGENT_ACTOR_HEADER, get_client

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/bridge", tags=["bridge"])

# How long POST /send waits for the app's verdict before answering "still
# importing" -- long enough for an ordinary mesh, short enough for a phone.
SEND_WAIT_S = 90.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    # SQLite (dev) hands timestamps back naive; Postgres aware.
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def _device_for_key(db: AsyncSession, key: str | None) -> tuple[BridgeDevice | None, str]:
    if not key:
        return None, "no device key -- pair this app first"
    device = (await db.execute(select(BridgeDevice).where(BridgeDevice.key_hash == hash_key(key)))).scalar_one_or_none()
    if device is None:
        return None, "unknown device key (revoked?) -- pair this app again"
    if _aware(device.expires_at) <= _utcnow():
        return None, "device key expired -- pair this app again"
    return device, ""


async def _device(request: Request, db: AsyncSession = Depends(get_db)) -> BridgeDevice:
    device, why = await _device_for_key(db, _extract_token(request.headers.get("authorization"), None))
    if device is None:
        raise HTTPException(401, why)
    return device


def _device_public(d: BridgeDevice) -> dict:
    return {"id": str(d.id), "app": d.app, "name": d.name,
            "created_at": d.created_at.isoformat() if d.created_at else None,
            "expires_at": _aware(d.expires_at).isoformat(),
            "last_seen_at": _aware(d.last_seen_at).isoformat() if d.last_seen_at else None,
            "online": bool(hub.of_device(str(d.id)))}


# ---------------------------------------------------------------- pairing ----
class PairAsk(BaseModel):
    app: str
    name: str = Field(min_length=1, max_length=80)


@router.post("/device/pair")
async def ask_to_pair(payload: PairAsk, request: Request):
    """Unauthenticated by necessity -- it is how a plugin gets a key at all --
    but all it can do is put a line on the Settings page for the person to
    approve. The code it returns is shown there too."""
    if payload.app not in APPS:
        raise HTTPException(400, f"app must be one of {APPS}")
    try:
        req, secret = pairing.create(payload.app, payload.name.strip(), request.client.host if request.client else "?")
    except PairingError as exc:
        raise HTTPException(429, str(exc)) from exc
    log.info("bridge: pairing requested by %s '%s' from %s (code %s)", req.app, req.name, req.remote, req.code)
    return {"request_id": req.id, "secret": secret, "code": req.code}


class PairPoll(BaseModel):
    secret: str


@router.post("/device/pair/{request_id}/poll")
async def poll_pairing(request_id: str, payload: PairPoll):
    return pairing.poll(request_id, payload.secret)


@router.get("/pairing")
async def list_pairing_requests():
    return [r.public() for r in pairing.pending()]


@router.post("/pairing/{request_id}/approve")
async def approve_pairing(request_id: str, db: AsyncSession = Depends(get_db)):
    try:
        req = pairing.get_pending(request_id)
    except PairingError as exc:
        raise HTTPException(404, str(exc)) from exc
    key = new_device_key()
    device = BridgeDevice(app=req.app, name=req.name, key_hash=hash_key(key), expires_at=_utcnow() + DEVICE_KEY_LIFETIME)
    db.add(device)
    await db.commit()
    req.status, req.key, req.expires_at = "approved", key, _aware(device.expires_at)
    log.info("bridge: approved %s '%s' (device %s)", req.app, req.name, device.id)
    return _device_public(device)


@router.post("/pairing/{request_id}/deny", status_code=204)
async def deny_pairing(request_id: str):
    try:
        pairing.get_pending(request_id).status = "denied"
    except PairingError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/devices")
async def list_devices(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(BridgeDevice).order_by(BridgeDevice.created_at.desc()))).scalars().all()
    return [_device_public(d) for d in rows]


@router.delete("/devices/{device_id}", status_code=204)
async def revoke_device(device_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await db.execute(delete(BridgeDevice).where(BridgeDevice.id == device_id))
    await db.commit()
    await hub.drop_device(str(device_id), "device revoked -- pair this app again")


# ------------------------------------------------------------ connection ----
def _pc_info(hello: dict) -> dict:
    pc = hello.get("pc") if isinstance(hello.get("pc"), dict) else {}
    providers = pc.get("providers", [] if pc.get("problem") else ["claude"])  # older companions
    projects = [{"name": str(p.get("name") or "")[:200], "folders": [str(f)[:500] for f in p.get("folders") or []][:50]}
                for p in (pc.get("projects") or [])[:50] if isinstance(p, dict) and p.get("folders")]
    return {"folders": [str(f)[:500] for f in (pc.get("folders") or [])[:50]], "projects": projects,
            "providers": [p for p in ("claude", "codex", "agy") if isinstance(providers, list) and p in providers],
            "autostart": pc.get("autostart") if isinstance(pc.get("autostart"), bool) else None,
            "inbox": str(pc.get("inbox") or "")[:500], "tasks": str(pc.get("tasks") or "")[:500],
            "problem": str(pc.get("problem") or "")[:300]}


@router.websocket("/device/ws")
async def bridge_ws(websocket: WebSocket):
    # The http middleware never sees a websocket scope. Accept first, then
    # close with a reason, so the plugin can tell "expired" from "offline".
    await websocket.accept()
    async with async_session_maker() as db:
        device, why = await _device_for_key(db, _extract_token(websocket.headers.get("authorization"), None))
        if device is not None:
            device.last_seen_at = _utcnow()
            await db.commit()
            device_id, app, name = str(device.id), device.app, device.name
    if device is None:
        await websocket.close(code=4401, reason=why)
        return
    client = None
    try:
        hello = json.loads(await websocket.receive_text())
        if hello.get("type") != "hello":
            await websocket.close(code=4400, reason="expected hello")
            return
        features = [str(f)[:20] for f in (hello.get("features") or [])[:10]]
        client = hub.register(device_id, app, name, str(hello.get("version") or "")[:40], websocket, features,
                              _pc_info(hello) if app == "pc" else None)
        await websocket.send_text(json.dumps({"type": "welcome", "client_id": client.id}))
        while True:
            frame = await websocket.receive()
            if frame["type"] == "websocket.disconnect":
                break
            if frame.get("bytes") is not None:
                await hub.to_viewer(client, frame["bytes"])
                continue
            try:
                msg = json.loads(frame.get("text") or "")
            except ValueError:
                continue
            if msg.get("type") == "ping":
                await websocket.send_text('{"type":"pong"}')
            elif msg.get("type") == "view":
                await hub.to_viewer(client, frame["text"])
            else:
                hub.handle_message(client, msg)
    except (WebSocketDisconnect, RuntimeError, ValueError):
        pass
    finally:
        if client is not None:
            viewer = hub.viewers.pop(client.id, None)
            hub.unregister(client)
            if viewer is not None:
                try:
                    await viewer.close(code=4410, reason="the app disconnected")
                except RuntimeError:  # the page closed first
                    pass


@router.websocket("/view/{client_id}/ws")
async def view_ws(websocket: WebSocket, client_id: str):
    """The page's side of a live view: relays between it and one connected app."""
    await websocket.accept()
    if not await check_ws_auth(websocket):
        await websocket.close(code=4401, reason="invalid API token")
        return
    client = hub.get(client_id)
    if client is None or "view" not in client.features:
        await websocket.close(code=4404, reason="that app is not connected or can't show its viewport")
        return
    previous = hub.viewers.get(client_id)
    hub.viewers[client_id] = websocket
    if previous is not None:
        try:
            await previous.close(code=4409, reason="opened on another screen")
        except RuntimeError:
            pass
    try:
        while True:
            try:
                msg = json.loads(await websocket.receive_text())
            except ValueError:
                continue
            if isinstance(msg, dict):
                await hub.view_command(client, msg)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if hub.viewers.get(client_id) is websocket:
            del hub.viewers[client_id]
            try:
                await hub.view_command(client, {"op": "stop"})
            except Exception:  # the app is gone too
                pass


@router.get("/device/me")
async def device_me(device: BridgeDevice = Depends(_device)):
    return _device_public(device)


@router.get("/device/assets/{asset_id}/file")
async def device_asset_file(asset_id: uuid.UUID, request: Request, format: str | None = None,
                            device: BridgeDevice = Depends(_device), db: AsyncSession = Depends(get_db)):
    """Only what was sent to this device -- a device key is not a key to the library."""
    if str(asset_id) not in hub.offered.get(str(device.id), set()):
        raise HTTPException(403, "this asset was not sent to this device")
    if format == "abc":
        asset = await db.get(Asset, asset_id)
        if asset is None:
            raise HTTPException(404, "Asset not found")
        if asset.mime_type == GROOM_MIME:
            storage = get_storage()
            try:
                abc_path = await groom_ue_abc_path(asset.storage_key, lambda: storage.get_object(asset.storage_key))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            return asset_response.stream_payload(
                request, abc_path, 0, ABC_MIME, asset_response.payload_etag(asset.storage_key + "#ue-abc")
            )
    return await get_asset_file(request, asset_id, db)


@router.get("/clients")
async def list_clients():
    return [c.public() for c in hub.clients()]


class BridgeSend(BaseModel):
    asset_id: uuid.UUID
    client_id: str


async def _asset_project(db: AsyncSession, asset: Asset) -> Project | None:
    """A library asset names its project directly; a cell's asset through its
    node's track."""
    project_id = asset.project_id
    if project_id is None and asset.node_id is not None:
        node = await db.get(Node, asset.node_id)
        track = await db.get(Track, node.track_id) if node else None
        project_id = track.project_id if track else None
    return await db.get(Project, project_id) if project_id else None


@router.post("/send")
async def send_to_app(payload: BridgeSend, db: AsyncSession = Depends(get_db)):
    client = hub.get(payload.client_id)
    if client is None or client.app == "pc":
        raise HTTPException(409, "That app is not connected any more -- open it (with the Orchestrator plugin) and try again")
    asset = await db.get(Asset, payload.asset_id)
    if asset is None:
        raise HTTPException(404, "Asset not found")
    storage = get_storage()
    path = storage.path_of(asset.storage_key)
    if not path.is_file():
        raise HTTPException(404, "Asset file missing")
    project = await _asset_project(db, asset)
    filename = await resolve_download_name(db, asset)
    stem, _, ext = filename.rpartition(".")
    fmt = ext.lower() if stem else ""
    kind = getattr(asset.kind, "value", asset.kind)
    mime_type = asset.mime_type
    size = max(0, path.stat().st_size - storage.payload_offset(asset.storage_key))
    url = f"/api/bridge/device/assets/{asset.id}/file"
    if client.app == "unreal" and asset.mime_type == GROOM_MIME:
        try:
            abc_path = await groom_ue_abc_path(asset.storage_key, lambda: storage.get_object(asset.storage_key))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        filename = f"{stem or filename}.abc"
        fmt = "abc"
        mime_type = ABC_MIME
        size = abc_path.stat().st_size
        url = f"{url}?format=abc"
    item = {
        "id": str(asset.id),
        "name": stem or filename,
        "filename": filename,
        "format": fmt,
        "kind": kind,
        "mime_type": mime_type,
        "size": size,
        "url": url,
        "project_id": str(project.id) if project else None,
        "project_name": project.name if project else None,
    }
    try:
        result = await hub.send_import(client, item, SEND_WAIT_S)
    except BridgeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"client": client.public(), **result}


@router.get("/device/targets")
async def list_targets(_: BridgeDevice = Depends(_device), db: AsyncSession = Depends(get_db)):
    """Every project with its graphs as a pre-order DFS tree: the main grid (id null,
    depth 0) first, followed by sub-dashboards ordered under their owning parent scope."""
    projects = (await db.execute(select(Project).order_by(Project.name))).scalars().all()
    dashboards = (await db.execute(select(Dashboard))).scalars().all()
    owner_rows = (
        await db.execute(
            select(Dashboard.id, Track.dashboard_id)
            .join(Node, Dashboard.owner_node_id == Node.id)
            .join(Track, Node.track_id == Track.id)
        )
    ).all()
    parent_by_dash: dict[uuid.UUID, uuid.UUID | None] = {dash_id: parent_id for dash_id, parent_id in owner_rows}

    by_project: dict[uuid.UUID, list[Dashboard]] = {}
    for d in dashboards:
        by_project.setdefault(d.project_id, []).append(d)

    out = []
    for p in projects:
        ds = by_project.get(p.id, [])
        valid_ids = {d.id for d in ds}
        children_by_parent: dict[uuid.UUID | None, list[Dashboard]] = {}
        for d in ds:
            pid = parent_by_dash.get(d.id)
            if pid not in valid_ids or pid == d.id:
                pid = None
            children_by_parent.setdefault(pid, []).append(d)
        for sibs in children_by_parent.values():
            sibs.sort(key=lambda d: ((d.name or "").strip() == "", (d.name or "").lower(), str(d.id)))

        graphs = [
            {
                "id": None,
                "name": "Main",
                "parent_id": None,
                "depth": 0,
                "path": "Main",
                "has_children": bool(children_by_parent.get(None)),
            }
        ]
        visited: set[uuid.UUID] = set()

        def walk(parent_id: uuid.UUID | None, depth: int, parent_path: str) -> None:
            for d in children_by_parent.get(parent_id, []):
                if d.id in visited:
                    continue
                visited.add(d.id)
                label = (d.name or "").strip() or f"Sub-dashboard {str(d.id)[:8]}"
                path = label if depth == 1 else f"{parent_path} / {label}"
                kids = [c for c in children_by_parent.get(d.id, []) if c.id not in visited]
                graphs.append(
                    {
                        "id": str(d.id),
                        "name": label,
                        "parent_id": str(parent_id) if parent_id is not None else None,
                        "depth": depth,
                        "path": path,
                        "has_children": bool(kids),
                    }
                )
                walk(d.id, depth + 1, path)

        walk(None, 1, "Main")
        for d in sorted(ds, key=lambda x: ((x.name or "").strip() == "", (x.name or "").lower(), str(x.id))):
            if d.id not in visited:
                visited.add(d.id)
                label = (d.name or "").strip() or f"Sub-dashboard {str(d.id)[:8]}"
                graphs.append(
                    {
                        "id": str(d.id),
                        "name": label,
                        "parent_id": None,
                        "depth": 1,
                        "path": label,
                        "has_children": False,
                    }
                )

        out.append({"id": str(p.id), "name": p.name, "graphs": graphs})
    return out


async def _new_row_cell(project_id: uuid.UUID, dashboard_id: uuid.UUID | None, db: AsyncSession) -> dict:
    """A new row at the bottom of the graph with an empty `asset.single` cell in its first
    asset column. Through the real routes (in-process), so ordering, column parity and the
    page's live update are theirs, not re-derived here."""
    start = await scope_start_kind(db, project_id, dashboard_id)
    step = 1 if start == NodeKind.workflow else 0
    async with get_client(agent=False) as http:
        r = await http.post("/api/tracks", json={"project_id": str(project_id),
                                                 "dashboard_id": str(dashboard_id) if dashboard_id else None})
        if not r.is_success:
            raise HTTPException(r.status_code, f"creating the row failed: {r.text}")
        track = r.json()
        r = await http.post("/api/nodes", json={"track_id": track["id"], "step_index": step, "kind": "asset",
                                                "node_type": "asset.single"})
        if not r.is_success:
            await http.delete(f"/api/tracks/{track['id']}")
            raise HTTPException(r.status_code, f"placing the cell failed: {r.text}")
        return {"track_id": track["id"], "node_id": r.json()["id"]}


async def _drop_row(track_id: str) -> None:
    async with get_client(agent=False) as http:
        await http.delete(f"/api/tracks/{track_id}")


@router.post("/device/upload", status_code=201)
async def upload_from_app(
    file: UploadFile,
    request: Request,
    project_id: uuid.UUID = Form(...),
    dashboard_id: str = Form(""),
    place: bool = Form(True),
    source_path: str = Form(""),
    groom: bool = Form(False),
    diagnostics: str = Form(""),
    material_fixups: str = Form(""),
    device: BridgeDevice = Depends(_device),
    db: AsyncSession = Depends(get_db),
):
    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "Project not found")
    dash_id = uuid.UUID(dashboard_id) if dashboard_id.strip() else None
    if dash_id is not None:
        dash = await db.get(Dashboard, dash_id)
        if dash is None or dash.project_id != project_id:
            raise HTTPException(404, "That graph is not in this project")
    meta = {"source": "bridge", "bridge_app": device.app, "bridge_device": device.name}
    if source_path:
        meta["bridge_path"] = source_path[:500]
    if diagnostics:
        # what the plugin saw (e.g. Unreal's materials), so a bad export can be read here, not copied by hand
        meta["bridge_diag"] = diagnostics[:20000]
    if groom:
        meta["groom"] = True  # an Unreal Groom .abc (Groom Exporter add-on), not just a hair cache
    data = await file.read()
    filename = file.filename
    content_type = file.content_type
    if is_ue_groom_binary(data):
        try:
            data = await asyncio.to_thread(ue_groom_to_abc, data)
        except ValueError as exc:
            raise HTTPException(422, f"Could not convert Unreal groom to Alembic: {exc}") from exc
        stem = upload_name(filename) or "groom"
        filename = f"{stem}.abc"
        content_type = ABC_MIME
        meta["groom"] = True
    if material_fixups:
        # Textures the exporter couldn't bake (Unreal's glTF exporter + a Substrate material =
        # black), sent as tex_* parts and written into the GLB's materials (core/glb_patch.py).
        form = await request.form()
        images = {k: await v.read() for k, v in form.multi_items() if k.startswith("tex_") and hasattr(v, "read")}
        try:
            data, changed = await asyncio.to_thread(add_material_textures, data, json.loads(material_fixups), images)
        except (ValueError, KeyError) as exc:
            changed = [f"failed: {exc}"]
        meta["bridge_textures"] = changed
    if data[:4] == b"glTF":
        try:
            data, dedup_info = await asyncio.to_thread(deduplicate_glb_vertices, data)
            if dedup_info.get("changed"):
                meta["bridge_dedup"] = {
                    "vertices_before": dedup_info["vertices_before"],
                    "vertices_after": dedup_info["vertices_after"],
                }
        except Exception as exc:
            log.warning("bridge: glb vertex dedup failed, keeping original: %s", exc)
    if not place:
        asset = await create_library_asset(db, project_id, data, content_type, filename, meta)
        placed = None
    else:
        # The cell OWNS the file (an asset.single, like an upload made in the cell itself), not a
        # reference to a library asset: node_id and project_id are alternatives, never both.
        placed = await _new_row_cell(project_id, dash_id, db)
        try:
            mime_type, kind = resolve_upload(data, content_type)
            key = await get_storage().put_object(data, mime_type, prefix="uploads", kind=kind)
            node = await db.get(Node, uuid.UUID(placed["node_id"]))
            asset = Asset(node_id=node.id, storage_key=key, mime_type=mime_type, kind=kind, selected=True,
                          meta=meta, name=upload_name(filename))
            db.add(asset)
            node.status = NodeStatus.done
            await db.commit()
            await db.refresh(asset)
        except Exception:
            await db.rollback()
            await _drop_row(placed["track_id"])
            raise
    log.info("bridge: %s '%s' uploaded %s into project %s%s", device.app, device.name, asset.id, project_id,
             f" (cell {placed['node_id']})" if placed else "")
    return {"asset": to_asset_read(asset).model_dump(mode="json"), "placed": placed}


# ----------------------------------------------------- the PC companion ----
# Agents on the person's PC. The runner holds the chats and turns; these routes
# only check the device key and pass its own id along, so one PC can never read
# or answer another's turn.


class PcControl(BaseModel):
    action: Literal["shutdown", "autostart_on", "autostart_off"]
    device_id: str


@router.post("/pc/{client_id}/control")
async def pc_control(client_id: str, payload: PcControl, request: Request):
    """Page-only. Bind the action to the exact connection the person sees."""
    if request.headers.get(AGENT_ACTOR_HEADER, "").lower() == "agent":
        raise HTTPException(403, "Only the person can operate the PC controls")
    client = hub.get(client_id)
    if not client or client.app != "pc" or client.device_id != payload.device_id:
        raise HTTPException(409, "That PC is not connected")
    if "pc_control" not in client.features:
        raise HTTPException(409, "Update Orchestrator PC first")
    if client.pending:
        raise HTTPException(409, "That PC is handling another request")
    try:
        result = await hub.request(client, {"type": "pc_control", "action": payload.action}, 10)
    except asyncio.TimeoutError:
        raise HTTPException(504, "No confirmation from the PC. Check its state before trying again.")
    except BridgeError as exc:
        raise HTTPException(409, str(exc))
    if not result["ok"]:
        raise HTTPException(409, result["message"] or "The PC refused the request")
    if payload.action != "shutdown":
        client.pc["autostart"] = payload.action == "autostart_on"
    return client.public()


async def _pc_device(device: BridgeDevice = Depends(_device)) -> str:
    if device.app != "pc":
        raise HTTPException(403, "only the PC companion runs agents")
    return str(device.id)


@router.get("/device/agent/runs")
async def agent_runs(device_id: str = Depends(_pc_device)):
    return await _call("GET", f"/pc/{device_id}/runs")


@router.get("/device/agent/runs/{run_id}/input")
async def agent_input(run_id: uuid.UUID, after: int = 0, device_id: str = Depends(_pc_device)):
    return await _call("GET", f"/pc/{device_id}/runs/{run_id.hex}/input", params={"after": after}, timeout=60.0)


@router.post("/device/agent/runs/{run_id}/output")
async def agent_output(run_id: uuid.UUID, request: Request, device_id: str = Depends(_pc_device)):
    return await _call("POST", f"/pc/{device_id}/runs/{run_id.hex}/output", content=await request.body(),
                       headers={"Content-Type": "application/json"})


@router.post("/device/agent/desktop")
async def agent_desktop(request: Request, device_id: str = Depends(_pc_device)):
    """Each desktop program compares its own chat list independently."""
    client = next((c for c in hub.of_device(device_id) if c.app == "pc"), None)
    if client is None:
        raise HTTPException(503, "not connected yet")
    body = await request.json()
    provider = body.get("provider") or "claude"
    if provider == "claude":
        client.pc["desktop_hidden"] = int(body.get("hidden") or 0)
    if "projects" in body:  # may have changed in Claude Desktop since the hello
        now = _pc_info({"pc": body})
        client.pc.update(folders=now["folders"], projects=now["projects"])
    pc = {"device_id": device_id, "name": client.name, "inbox": client.pc["inbox"]}
    # A runner awaiting restart must not mistake Codex/Antigravity threads for Claude sessions.
    endpoint = {"codex": "codex-desktop", "agy": "agy-desktop"}.get(provider, "desktop")
    return await _call("POST", f"/pc/{device_id}/{endpoint}", json={"chats": body["chats"], "pc": pc, **_self_check()})


@router.post("/device/agent/desktop/{session_id}")
async def agent_desktop_entries(session_id: uuid.UUID, request: Request, device_id: str = Depends(_pc_device)):
    return await _call("POST", f"/pc/{device_id}/desktop/{session_id}", content=await request.body(),
                       headers={"Content-Type": "application/json"}, timeout=60.0)


async def _pc_chat(chat_id: str, device_id: str = Depends(_pc_device)) -> str:
    """The runner's path for a chat, once it is known to run on this PC."""
    if not re.fullmatch(r"[0-9a-f]{12}", chat_id):
        raise HTTPException(400, "Invalid chat id")
    path = f"/pc/{device_id}/chats/{chat_id}"
    res = await _call("GET", path)
    if res.status_code != 200:
        raise HTTPException(404, "That chat does not run on this PC")
    return path


@router.post("/device/agent/chats/{chat_id}/screenshot-approval", status_code=204)
async def screenshot_approval(chat_id: str, request: Request, _: str = Depends(_pc_chat)):
    window = str((await request.json()).get("window") or "")[:300]
    await ask_person(chat_id, "pc.screenshot", f"Capture window “{window}”" if window else "Capture the whole PC screen")


@router.get("/device/agent/chats/{chat_id}/files/{file_id}/{name}")
async def agent_file(file_id: str, name: str, chat: str = Depends(_pc_chat)):
    if not re.fullmatch(r"[0-9a-f]{8}", file_id):
        raise HTTPException(404, "Not found")
    return await _call("GET", f"{chat}/files/{file_id}/{quote(name, safe='')}")


@router.get("/device/agent/chats/{chat_id}/task")
async def agent_task(chat: str = Depends(_pc_chat)):
    return await _call("GET", f"{chat}/task")


@router.post("/device/agent/chats/{chat_id}/result")
async def agent_task_result(request: Request, chat: str = Depends(_pc_chat)):
    return await _call("POST", f"{chat}/result", content=await request.body(), headers={"Content-Type": "application/json"},
                       timeout=120.0)


@router.get("/device/agent/chats/{chat_id}/assets/{asset_id}")
async def agent_asset(asset_id: uuid.UUID, request: Request, _: str = Depends(_pc_chat), db: AsyncSession = Depends(get_db)):
    """Any asset, unlike a plugin's own downloads: the agent in this chat works
    with the whole library through MCP anyway."""
    return await get_asset_file(request, asset_id, db, download=True)


@router.post("/device/agent/chats/{chat_id}/send", status_code=201)
async def agent_send_file(chat_id: str, file: UploadFile, caption: str = Form("", max_length=1000), _: str = Depends(_pc_chat),
                          db: AsyncSession = Depends(get_db)):
    """A file from the PC -> an asset, shown in the chat."""
    asset = await upload_asset(file, db)
    shown = await attach_media(chat_id, AgentMediaAttach(asset_id=asset.id, caption=caption), db)
    return {"asset_id": str(asset.id), "shown": shown.status_code == 200}


def pc_for_chat(client_id: str | None, folder: str | None, task: str | None = None, *, provider: str = "claude") -> dict:
    """Which PC and folder a new chat gets, taken from what that PC itself
    offers right now -- never a path typed on the page."""
    client = hub.get(client_id or "")
    if client is None or client.app != "pc":
        raise HTTPException(409, "That PC is not connected. Start the companion program on it.")
    if provider not in client.pc["providers"]:
        raise HTTPException(409, f"{client.name}: {provider} is unavailable on this PC (start.cmd --setup)")
    if task is not None:
        folder = client.pc["tasks"] + ("\\" if "\\" in client.pc["tasks"] else "/") + task
    elif folder not in client.pc["folders"]:
        raise HTTPException(400, "That folder is not allowed on the PC (the companion's settings there decide)")
    return {"device_id": client.device_id, "name": client.name, "folder": folder, "inbox": client.pc["inbox"]}


class AgentWake(BaseModel):
    device_id: str
    provider: str = "claude"


@router.post("/agent/wake", status_code=204)
async def wake_agent(payload: AgentWake):
    """The runner has a turn for this PC."""
    pcs = [c for c in hub.of_device(payload.device_id) if c.app == "pc"]
    if pcs and not any(payload.provider in c.pc["providers"] for c in pcs):
        raise HTTPException(400, f"{payload.provider} is unavailable on this PC (start.cmd --setup)")
    if not await hub.wake_agent(payload.device_id):
        raise HTTPException(409, "That PC is not connected")


PLUGINS_DIR = Path(__file__).resolve().parents[2] / "bridge_plugins"


@router.get("/device/agent/program", dependencies=[Depends(_pc_device)])
async def agent_program():
    """The companion itself, for its own update."""
    return await download_plugin("pc")


@router.get("/plugins/{app}.zip")
async def download_plugin(app: str):
    """The plugin itself, zipped on the fly from bridge_plugins/ so the page's
    download is always the deployed version. Blender: files at the zip root
    (an extension, Blender 4.2+: Install from Disk). Unreal: the
    OrchestratorBridge folder, to drop into a project's Plugins/."""
    roots = {"blender": (PLUGINS_DIR / "blender" / "orchestrator_bridge", False),
             "unreal": (PLUGINS_DIR / "unreal" / "OrchestratorBridge", True),
             "pc": (PLUGINS_DIR / "pc" / "OrchestratorPC", True)}
    if app not in roots:
        raise HTTPException(404, "Unknown plugin")
    root, keep_folder = roots[app]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*")):
            if path.is_dir() or "__pycache__" in path.parts:
                continue
            rel = path.relative_to(root.parent if keep_folder else root)
            zf.write(path, rel.as_posix())
        if app == "blender":
            # one copy of the groom pre-check for the scenes and the add-on (see its header)
            zf.write(PLUGINS_DIR.parent / "blender_addons" / "groom_precheck.py", "groom_precheck.py")
        if app == "pc":
            zf.write(PLUGINS_DIR / "blender" / "orchestrator_bridge" / "wsclient.py", "OrchestratorPC/wsclient.py")
    name = {"blender": "orchestrator_bridge_blender.zip", "unreal": "OrchestratorBridge_unreal.zip", "pc": "OrchestratorPC.zip"}[app]
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})
