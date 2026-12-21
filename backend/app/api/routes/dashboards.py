"""Sub-dashboards and the smart pointers that reach them.

A **smart pointer** is an `asset.subgraph` node whose `subgraph_dashboard_id`
names a dashboard. It is a *reference*, not containment: several pointers may
name the same dashboard, and a pointer loop (A -> B -> A) is perfectly legal --
diving in is one deliberate click and you come back through navigation history,
not through structure. There is deliberately no menu listing every dashboard.

Reachability is guaranteed structurally instead, by two rules:

1. A subgraph node can never be moved out of the dashboard it was created in
   (enforced in nodes.py's move/update paths).
2. The dashboard's *main* pointer -- `Dashboard.owner_node_id` -- cannot be
   deleted while the dashboard still holds anything.

Together those make the main pointers a spanning tree rooted at the project's
main grid, so every non-empty dashboard has a path home. Every additional
pointer is a non-tree edge, which is exactly why deleting one is always safe.
"""

import random
import shutil
import uuid
from collections import deque
from pathlib import PurePosixPath
from tempfile import TemporaryFile
from urllib.parse import quote
from zipfile import ZipFile

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app.db.base import get_db
from app.core.asset_types import SUBGRAPH_NODE_TYPE, resolve_asset_node
from app.core.subgraph_copy import copy_dashboard_contents
from app.core.storage import build_asset_url, get_storage
from app.core.track_order import ordered_tracks
from app.core.ws_manager import ws_manager
from app.api.routes.assets import asset_download_name, clean_name, to_asset_read
from app.db.models import Asset, Dashboard, Node, NodeKind, NodeStatus, Track
from app.schemas.schemas import (
    DashboardCreate,
    DashboardRead,
    DashboardRename,
    PointerCreate,
    SetDashboardResult,
    TransferOwnership,
)

router = APIRouter(prefix="/api", tags=["dashboards"])


async def _dashboard_of_node(db: AsyncSession, node: Node) -> uuid.UUID | None:
    """Which grid scope a node sits in (None = the project's main grid)."""
    track = await db.get(Track, node.track_id)
    return track.dashboard_id if track else None


async def _live_node_count(db: AsyncSession, dashboard_id) -> int:
    result = await db.execute(
        select(Node.id)
        .join(Track, Track.id == Node.track_id)
        .where(Track.dashboard_id == dashboard_id, Node.status != NodeStatus.discarded)
    )
    return len(result.all())


async def _pointers_to(db: AsyncSession, dashboard_id) -> list[Node]:
    result = await db.execute(
        select(Node).where(Node.subgraph_dashboard_id == dashboard_id, Node.status != NodeStatus.discarded)
    )
    return list(result.scalars().all())


async def _owner_chain_reaches_root(db: AsyncSession, start_dashboard_id, *, forbidden_id) -> bool:
    """Walk the ownership chain up from `start_dashboard_id` and report whether
    it reaches the project's main grid without passing through `forbidden_id`.

    This is the transfer guard, and it is cheap on purpose: ownership is a
    *tree* (one owner per dashboard), so this follows one `owner_node_id` per
    hop rather than exploring the pointer graph, which may contain loops.

    The case it exists to reject: handing dashboard B's ownership to a pointer
    that lives somewhere only reachable *through* B. The chain would then close
    into a ring -- B owned from inside its own subtree -- and every dashboard in
    that ring becomes unreachable from the main grid while still holding work.

    Legitimate cross-links are unaffected. If A1 owns B, A2 owns C, and C holds
    a second pointer C3 into B, then moving B's ownership to C3 walks C -> A ->
    main, never meets B, and is allowed (as is moving it back).
    """
    seen: set[uuid.UUID] = set()
    current = start_dashboard_id
    while current is not None:
        if current == forbidden_id:
            return False
        if current in seen:
            # Only reachable if the ownership tree is already corrupt; treat it
            # as "does not reach root" rather than spinning.
            return False
        seen.add(current)
        dashboard = await db.get(Dashboard, current)
        if dashboard is None or dashboard.owner_node_id is None:
            return False
        owner = await db.get(Node, dashboard.owner_node_id)
        if owner is None:
            return False
        current = await _dashboard_of_node(db, owner)
    # Fell out at None -- the main grid, which is always reachable.
    return True


async def _collect_preview_assets(db: AsyncSession, dashboard: Dashboard, *, pool_limit: int = 40) -> list[Asset]:
    """A container-style sub-dashboard -- many settled pieces and no single
    "the" result (e.g. a district holding several landmarks) -- gets a
    collage preview instead of demanding one asset be chosen: the faces of
    its own descendant asset nodes, first `pool_limit` that actually resolve
    to something.

    Requires TWO things at every level of the walk, both deliberate (see
    Dashboard.asset_only_view in models.py): a result already set means it's
    a convergent dashboard, not a container, and that single face is
    authoritative; `asset_only_view` is the explicit "this is a gallery"
    opt-in, so a workflow-heavy sub-dashboard that simply hasn't picked a
    result yet doesn't start showing an arbitrary picture mosaic instead of
    its normal empty state.

    Containers nest (a district holding landmarks, each holding its own
    front/back/left/right shots), and a direct child's own `face()` only
    reads *its* result_asset_id -- null for a container child -- so a naive
    one-level lookup goes empty the moment the chain is more than one
    subgraph deep. `_walk_container` descends through such children instead
    of stopping at them.

    Returned shuffled -- the frontend rotates a random few of these every few
    seconds (SubgraphNodeView's collage slideshow), and this is also the pool
    it rotates within, so a pool capped below the dashboard's true descendant
    count already only shows a random subset across the dashboard's whole
    lifetime, not just within one page load.
    """
    if dashboard.result_asset_id is not None or not dashboard.asset_only_view:
        return []
    assets = await _walk_container(db, dashboard, pool_limit=pool_limit, visited={dashboard.id})
    random.shuffle(assets)
    return assets


async def _walk_container(
    db: AsyncSession, dashboard: Dashboard, *, pool_limit: int, visited: set[uuid.UUID], depth: int = 0
) -> list[Asset]:
    """The actual descent for _collect_preview_assets, split out so only the
    outer call pays for the shuffle. `visited` guards a pointer loop (A -> B
    -> A is legal structure, per Dashboard's own docstring) and `depth` is a
    belt-and-suspenders cap -- cheap insurance against a very deep chain
    costing an unbounded number of queries even without a literal cycle.
    """
    if depth > 8:
        return []
    urls: list[Asset] = []
    for track in await ordered_tracks(db, dashboard.project_id, dashboard.id):
        result = await db.execute(
            select(Node)
            .where(Node.track_id == track.id, Node.kind == NodeKind.asset, Node.status != NodeStatus.discarded)
            .order_by(Node.step_index)
        )
        for node in result.scalars().all():
            if node.exclude_from_dashboard_preview:
                # Opted out from the node's own card -- "service" content
                # (e.g. a landmark's own prop sub-dashboards) that's a real
                # picture but shouldn't stand in for the container it sits in.
                continue
            # Not ASSET_NODE_TYPES.get(node_type): a hand-placed asset cell
            # (upload, "+ asset") has node_type NULL, and that lookup skipped
            # every one of them -- a container of uploads showed an empty collage.
            backend = resolve_asset_node(node)
            if backend is None:
                continue
            asset = await backend.face(db, node)
            if asset is not None:
                urls.append(asset)
            elif (
                node.node_type == SUBGRAPH_NODE_TYPE
                and node.subgraph_dashboard_id is not None
                and node.subgraph_dashboard_id not in visited
            ):
                child = await db.get(Dashboard, node.subgraph_dashboard_id)
                if child is not None and child.result_asset_id is None and child.asset_only_view:
                    urls.extend(
                        await _walk_container(
                            db, child, pool_limit=pool_limit - len(urls), visited=visited | {child.id}, depth=depth + 1
                        )
                    )
            if len(urls) >= pool_limit:
                return urls
    return urls


async def _read(db: AsyncSession, dashboard: Dashboard, node_count: int, pointer_count: int) -> DashboardRead:
    item = DashboardRead.model_validate(dashboard)
    item.node_count = node_count
    item.pointer_count = pointer_count
    if dashboard.result_asset_id is not None:
        item.result_asset_url = build_asset_url(dashboard.result_asset_id)
    else:
        # Whole AssetReads, not bare URLs: the collage has to know each piece's
        # kind -- a mesh drawn as an <img> is just a broken picture.
        item.preview_assets = [to_asset_read(a) for a in await _collect_preview_assets(db, dashboard)]
    return item


async def _claim_pointer_cell(db: AsyncSession, node_id) -> tuple[Node, Track]:
    """The checks shared by every path that turns an existing asset cell into
    the *owner* pointer of a brand-new dashboard (create_dashboard and
    copy_dashboard). Returns the cell and its track.

    Not used by add_pointer: that one attaches an *extra* pointer to a
    dashboard that already has an owner, and has its own same-project check
    instead -- deliberately left as it is rather than folded in here.
    """
    node = await db.get(Node, node_id)
    if node is None:
        raise HTTPException(404, "Node not found")
    if node.kind != NodeKind.asset:
        raise HTTPException(409, "Only an asset cell can become a subgraph pointer.")
    if node.subgraph_dashboard_id is not None:
        raise HTTPException(409, "This cell already points at a dashboard.")
    if node.created_by_node_id is not None:
        raise HTTPException(409, "A workflow's own output can't become a subgraph pointer -- use a free asset cell.")
    track = await db.get(Track, node.track_id)
    if track is None:
        raise HTTPException(409, "Node has no track.")
    return node, track


async def _broadcast_grid_changed(project_id, dashboard_id=None) -> None:
    payload: dict[str, str] = {"type": "grid_changed"}
    if dashboard_id is not None:
        payload["dashboard_id"] = str(dashboard_id)
    await ws_manager.broadcast(str(project_id), payload)


@router.post("/dashboards", response_model=DashboardRead, status_code=201)
async def create_dashboard(payload: DashboardCreate, db: AsyncSession = Depends(get_db)):
    """Turn an existing asset cell into a smart pointer on a brand-new,
    empty dashboard, and make it that dashboard's owner.

    Done in one call rather than "create node, then create dashboard" so a
    dashboard can never exist without the pointer that keeps it reachable.
    """
    node, track = await _claim_pointer_cell(db, payload.node_id)

    dashboard = Dashboard(
        project_id=track.project_id,
        name=payload.name or "",
        asset_only_view=bool(payload.asset_only_view),
    )
    db.add(dashboard)
    await db.flush()

    node.node_type = SUBGRAPH_NODE_TYPE
    node.subgraph_dashboard_id = dashboard.id
    dashboard.owner_node_id = node.id
    await db.commit()
    await db.refresh(dashboard)
    await _broadcast_grid_changed(dashboard.project_id, dashboard.id)
    return await _read(db, dashboard, 0, 1)


@router.post("/dashboards/{dashboard_id}/pointers", response_model=DashboardRead, status_code=201)
async def add_pointer(dashboard_id: uuid.UUID, payload: PointerCreate, db: AsyncSession = Depends(get_db)):
    """Point an additional asset cell at an existing dashboard. These extra
    pointers are non-tree edges: they never affect reachability, so unlike the
    owner they can be deleted at any time."""
    dashboard = await db.get(Dashboard, dashboard_id)
    if dashboard is None:
        raise HTTPException(404, "Dashboard not found")
    node = await db.get(Node, payload.node_id)
    if node is None:
        raise HTTPException(404, "Node not found")
    if node.kind != NodeKind.asset:
        raise HTTPException(409, "Only an asset cell can become a subgraph pointer.")
    if node.subgraph_dashboard_id is not None:
        raise HTTPException(409, "This cell already points at a dashboard.")

    track = await db.get(Track, node.track_id)
    if track is None or track.project_id != dashboard.project_id:
        raise HTTPException(409, "A pointer must live in the same project as the dashboard it opens.")

    node.node_type = SUBGRAPH_NODE_TYPE
    node.subgraph_dashboard_id = dashboard.id
    await db.commit()
    await db.refresh(dashboard)
    await _broadcast_grid_changed(dashboard.project_id, dashboard.id)
    return await _read(db, dashboard, await _live_node_count(db, dashboard.id), len(await _pointers_to(db, dashboard.id)))


@router.post("/dashboards/{dashboard_id}/copy", response_model=DashboardRead, status_code=201)
async def copy_dashboard(dashboard_id: uuid.UUID, payload: DashboardCreate, db: AsyncSession = Depends(get_db)):
    """Turn an existing asset cell into a smart pointer on a *copy* of an
    existing dashboard -- create_dashboard, except the new grid starts out
    holding a reproduction of another one instead of being empty.

    What "a copy" means is decided in core/subgraph_copy.py, one rule per kind:
    structure and workflow settings are genuinely copied, pictures come across
    as references (no file is ever duplicated), nested pointers stay pointers
    at the same sub-dashboards, and a workflow's own materialized output is not
    reproduced at all -- it's left as a hole to generate into.

    The new dashboard inherits `start_kind` because step indices are copied
    verbatim and column parity is per scope: a differing origin would put every
    copied workflow node in an asset column. It deliberately does NOT inherit
    `result_asset_id` -- a dashboard's result is one of its outputs, and the
    copy has none yet, so the new pointer shows no face until something is
    generated inside it and chosen.

    Placing the pointer inside the very dashboard being copied is allowed --
    which is exactly why the contents are copied BEFORE this cell is turned
    into a pointer. The other order snapshots the cell after it already points
    at the new dashboard, so the copy comes out holding a pointer at itself.
    Harmless (pointer loops are legal, and a non-owner pointer is always safe
    to delete) but not what anyone asked for. Copying never recurses into
    nested grids either way.
    """
    source = await db.get(Dashboard, dashboard_id)
    if source is None:
        raise HTTPException(404, "Dashboard not found")
    node, track = await _claim_pointer_cell(db, payload.node_id)
    if track.project_id != source.project_id:
        raise HTTPException(409, "A pointer must live in the same project as the dashboard it opens.")

    dashboard = Dashboard(
        project_id=source.project_id,
        name=payload.name or "",
        start_kind=source.start_kind,
        asset_only_view=source.asset_only_view if payload.asset_only_view is None else payload.asset_only_view,
    )
    db.add(dashboard)
    await db.flush()
    await copy_dashboard_contents(db, source, dashboard)

    node.node_type = SUBGRAPH_NODE_TYPE
    node.subgraph_dashboard_id = dashboard.id
    dashboard.owner_node_id = node.id

    await db.commit()
    await db.refresh(dashboard)
    await _broadcast_grid_changed(dashboard.project_id, dashboard.id)
    return await _read(db, dashboard, await _live_node_count(db, dashboard.id), 1)


@router.get("/dashboards/{dashboard_id}", response_model=DashboardRead)
async def get_dashboard(dashboard_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    dashboard = await db.get(Dashboard, dashboard_id)
    if dashboard is None:
        raise HTTPException(404, "Dashboard not found")
    return await _read(db, dashboard, await _live_node_count(db, dashboard.id), len(await _pointers_to(db, dashboard.id)))


def _unique_zip_name(label: str | None, used: set[str], *, folder: bool = False) -> str:
    name = clean_name(label) or ""
    name = "".join("_" if char in ':*?"<>|' else char for char in name).rstrip(". ")
    name = name or ("container" if folder else "asset")
    path = PurePosixPath(name)
    stem, suffix = (name, "") if folder else (path.stem, path.suffix)
    candidate = name
    index = 2
    while candidate.casefold() in used:
        candidate = f"{stem} ({index}){suffix}"
        index += 1
    used.add(candidate.casefold())
    return candidate


async def _collect_export_entries(db: AsyncSession, root: Dashboard) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    names_by_folder: dict[str, set[str]] = {"": set()}
    pending = deque([(root.id, "")])
    visited: set[uuid.UUID] = set()
    while pending:
        dashboard_id, parent = pending.popleft()
        if dashboard_id in visited:
            continue
        visited.add(dashboard_id)
        dashboard = await db.get(Dashboard, dashboard_id)
        if dashboard is None or dashboard.project_id != root.project_id:
            continue
        if dashboard.result_asset_id is not None:
            asset = await db.get(Asset, dashboard.result_asset_id)
            if asset is not None:
                name = _unique_zip_name(asset_download_name(asset, dashboard.name), names_by_folder[parent])
                entries.append((asset.storage_key, f"{parent}{name}"))
            continue
        if not dashboard.asset_only_view:
            continue

        folder = parent
        if dashboard.id != root.id:
            name = _unique_zip_name(dashboard.name, names_by_folder[parent], folder=True)
            folder = f"{parent}{name}/"
            names_by_folder[folder] = set()
        used = names_by_folder[folder]

        nodes = await db.scalars(
            select(Node)
            .join(Track, Track.id == Node.track_id)
            .where(Track.dashboard_id == dashboard.id, Node.kind == NodeKind.asset, Node.status != NodeStatus.discarded)
            .order_by(Track.id, Node.step_index, Node.id)
        )
        seen_assets: set[uuid.UUID] = set()
        for node in nodes:
            if node.node_type == SUBGRAPH_NODE_TYPE:
                if node.subgraph_dashboard_id is not None:
                    pending.append((node.subgraph_dashboard_id, folder))
                continue
            backend = resolve_asset_node(node)
            if backend is not None:
                for asset in await backend.outputs(db, node):
                    if asset.id in seen_assets:
                        continue
                    seen_assets.add(asset.id)
                    name = _unique_zip_name(asset_download_name(asset), used)
                    entries.append((asset.storage_key, f"{folder}{name}"))
    return entries


def _write_dashboard_zip(output, entries: list[tuple[str, str]]) -> int:
    storage = get_storage()
    with ZipFile(output, "w") as archive:
        for key, name in entries:
            with storage.path_of(key).open("rb") as source, archive.open(name, "w", force_zip64=True) as target:
                source.seek(storage.payload_offset(key))
                shutil.copyfileobj(source, target)
    size = output.tell()
    output.seek(0)
    return size


@router.get("/dashboards/{dashboard_id}/download")
async def download_dashboard(dashboard_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    dashboard = await db.get(Dashboard, dashboard_id)
    if dashboard is None:
        raise HTTPException(404, "Dashboard not found")
    entries = await _collect_export_entries(db, dashboard)
    if not entries:
        return Response(status_code=204)

    filename = f"{clean_name(dashboard.name) or 'container'}.zip"
    output = TemporaryFile()
    try:
        size = await run_in_threadpool(_write_dashboard_zip, output, entries)
    except FileNotFoundError as exc:
        output.close()
        raise HTTPException(404, "Asset file missing") from exc
    except BaseException:
        output.close()
        raise
    return StreamingResponse(
        iter(lambda: output.read(256 * 1024), b""),
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
            "Content-Length": str(size),
        },
        background=BackgroundTask(output.close),
    )


@router.patch("/dashboards/{dashboard_id}", response_model=DashboardRead)
async def rename_dashboard(dashboard_id: uuid.UUID, payload: DashboardRename, db: AsyncSession = Depends(get_db)):
    dashboard = await db.get(Dashboard, dashboard_id)
    if dashboard is None:
        raise HTTPException(404, "Dashboard not found")
    if payload.name is not None:
        dashboard.name = payload.name
    if payload.asset_only_view is not None:
        dashboard.asset_only_view = payload.asset_only_view
    await db.commit()
    await db.refresh(dashboard)
    await _broadcast_grid_changed(dashboard.project_id, dashboard.id)
    return await _read(db, dashboard, await _live_node_count(db, dashboard.id), len(await _pointers_to(db, dashboard.id)))


@router.post("/dashboards/{dashboard_id}/result", response_model=DashboardRead)
async def set_dashboard_result(dashboard_id: uuid.UUID, payload: SetDashboardResult, db: AsyncSession = Depends(get_db)):
    """Choose which asset inside this subgraph is its result -- the picture
    every pointer into it shows.

    Stored on the dashboard rather than on the pointer so two pointers can't
    drift to different faces. The asset must actually live in this subgraph:
    a face pointing at something in another grid would be a reference the user
    never made and can't see the origin of from here.
    """
    dashboard = await db.get(Dashboard, dashboard_id)
    if dashboard is None:
        raise HTTPException(404, "Dashboard not found")

    if payload.asset_id is None:
        dashboard.result_asset_id = None
    else:
        asset = await db.get(Asset, payload.asset_id)
        if asset is None:
            raise HTTPException(404, "Asset not found")
        owner = await db.get(Node, asset.node_id) if asset.node_id else None
        track = await db.get(Track, owner.track_id) if owner else None
        if track is None or track.dashboard_id != dashboard.id:
            raise HTTPException(409, "Pick an asset that lives inside this subgraph.")
        dashboard.result_asset_id = asset.id

    await db.commit()
    await db.refresh(dashboard)
    await _broadcast_grid_changed(dashboard.project_id, dashboard.id)
    return await _read(db, dashboard, await _live_node_count(db, dashboard.id), len(await _pointers_to(db, dashboard.id)))


@router.post("/dashboards/{dashboard_id}/transfer-ownership", response_model=DashboardRead)
async def transfer_ownership(dashboard_id: uuid.UUID, payload: TransferOwnership, db: AsyncSession = Depends(get_db)):
    """Hand the main-pointer role to another pointer at the same dashboard.

    Guarded by _owner_chain_reaches_root: the receiving pointer must sit
    somewhere that still reaches the main grid without going through this
    dashboard, or the ownership tree would close into a detached ring.
    """
    dashboard = await db.get(Dashboard, dashboard_id)
    if dashboard is None:
        raise HTTPException(404, "Dashboard not found")
    new_owner = await db.get(Node, payload.node_id)
    if new_owner is None:
        raise HTTPException(404, "Node not found")
    if new_owner.subgraph_dashboard_id != dashboard.id:
        raise HTTPException(409, "That node doesn't point at this dashboard.")
    if dashboard.owner_node_id == new_owner.id:
        return await _read(db, dashboard, await _live_node_count(db, dashboard.id), len(await _pointers_to(db, dashboard.id)))

    host = await _dashboard_of_node(db, new_owner)
    if not await _owner_chain_reaches_root(db, host, forbidden_id=dashboard.id):
        raise HTTPException(
            409,
            "That pointer is only reachable through this dashboard -- handing ownership there would cut both off from the main grid.",
        )

    dashboard.owner_node_id = new_owner.id
    await db.commit()
    await db.refresh(dashboard)
    await _broadcast_grid_changed(dashboard.project_id, dashboard.id)
    return await _read(db, dashboard, await _live_node_count(db, dashboard.id), len(await _pointers_to(db, dashboard.id)))


async def enforce_pointer_deletion(db: AsyncSession, node: Node) -> None:
    """Called from delete_node before a node goes away.

    - Not a pointer, or not the owner -> nothing to do; deleting a non-tree
      edge can't strand anything.
    - Owner of a dashboard that still holds work -> refuse. The user is told to
      go in and clear it first, which is what keeps "delete" from ever being a
      one-click way to lose a whole chart.
    - Owner of an *empty* dashboard -> allowed. If other pointers remain, one is
      auto-promoted to owner (chosen by creation order, so it's deterministic);
      the user's rule was that promotion should never block them. If this was
      the last pointer, the now-unreachable empty dashboard is deleted with it.
    """
    if node.subgraph_dashboard_id is None:
        return
    dashboard = await db.get(Dashboard, node.subgraph_dashboard_id)
    if dashboard is None:
        return
    if dashboard.owner_node_id != node.id:
        return

    if await _live_node_count(db, dashboard.id) > 0:
        raise HTTPException(
            409,
            "This is the main pointer of a subgraph that still has content -- open it and clear it out before deleting.",
        )

    others = [p for p in await _pointers_to(db, dashboard.id) if p.id != node.id]
    if others:
        others.sort(key=lambda n: (n.created_at is None, n.created_at, str(n.id)))
        dashboard.owner_node_id = others[0].id
        await db.flush()
        return

    dashboard.owner_node_id = None
    await db.flush()
    await db.delete(dashboard)
    await db.flush()
