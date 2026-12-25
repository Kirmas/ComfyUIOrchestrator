import uuid

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import google_batch
from app.core.agent_task import TaskError, existing_agent_task, revise_agent_task
from app.core import node_metadata
from app.core.asset_types import (
    ASSET_NODE_TYPES,
    RefAssetNode,
    SUBGRAPH_NODE_TYPE,
    SingleAssetNode,
    explicit_ref_asset,
    resolve_asset_node,
)
from app.core.node_types import drop_baked_params, resolve_effective_template, slot_count, slot_fields, unknown_param_keys
from app.api.routes.dashboards import _owner_chain_reaches_root, enforce_pointer_deletion
from app.core.grid_scope import scope_start_kind, set_scope_start_kind
from app.core.proxmox_power import power_manager
from app.core.queue import job_queue
from app.core.track_order import ordered_tracks, scope_of, splice_after
from app.core.subgraph_copy import workflow_node_copy
from app.core.storage import build_asset_url, get_storage
from app.core.upload_type import resolve_upload
from app.core.ws_manager import ws_manager
from app.mcp.client import AGENT_ACTOR_HEADER
from app.api.routes.assets import to_asset_read, upload_name
from app.db.base import get_db
from app.db.models import Asset, AssetKind, Dashboard, Job, JobStatusEnum, Node, NodeKind, NodeStatus, Project, Track
from app.schemas.schemas import AssetRead, JobRead, NodeCreate, NodeDuplicate, NodeGenerateRead, NodeMove, NodeRead, NodeUpdate, PickCandidate
from app.worker.tasks import (
    _asset_at_cell_index,
    _locate_output_row,
    _resume_orphaned_job,
    _splice_after_would_split_a_span,
    cancel_job,
    enqueue_node_job,
    has_room_for_output,
    own_output_nodes,
    resolve_node_inputs,
)

router = APIRouter(prefix="/api/nodes", tags=["nodes"])


def _opposite_kind(kind: NodeKind) -> NodeKind:
    return NodeKind.asset if kind == NodeKind.workflow else NodeKind.workflow


def _kind_for_step(start_kind: NodeKind, step_index: int) -> NodeKind:
    return start_kind if step_index % 2 == 0 else _opposite_kind(start_kind)


def _status_value(status) -> str:
    return status.value if hasattr(status, "value") else str(status)


async def _broadcast(db: AsyncSession, track_id, *events: dict) -> None:
    """Tell every open browser tab of the node's project what just changed --
    the page otherwise only learns about changes its own requests made, so an
    agent's create/delete/re-roll would leave a stale card on screen."""
    track = await db.get(Track, track_id)
    if track:
        for event in events:
            await ws_manager.broadcast(str(track.project_id), event)


def _node_event(node_id, status) -> dict:
    return {"type": "node", "node_id": str(node_id), "status": _status_value(status)}


async def _ensure_slot_free(db: AsyncSession, track_id, step_index: int, exclude_node_id=None) -> None:
    """Guards the (track_id, step_index) uniqueness invariant everything that
    reads a track's step sequence relies on (cell_index's position lookup,
    _claim_new_output_cell's empty-cell search, ...) -- a second live node claiming a slot
    already taken produces two nodes with no way to tell apart (2026-07-17
    incident, first found via CREATE). update_node needs this same guard:
    a node's row/column now only ever changes by reassigning track_id/
    step_index (there's no cosmetic-only position anymore -- see
    Grid.tsx's dropAssetAt/applyRowMove), so the identical collision is
    just as reachable through PATCH. A discarded node doesn't count --
    that's the re-roll pattern (reroll_node below), a fresh node
    deliberately taking its place."""
    stmt = select(Node).where(
        Node.track_id == track_id,
        Node.step_index == step_index,
        Node.status != NodeStatus.discarded,
    )
    if exclude_node_id is not None:
        stmt = stmt.where(Node.id != exclude_node_id)
    existing = await db.execute(stmt)
    if existing.scalars().first() is not None:
        raise HTTPException(409, "A node already exists at this track/step")


async def _ensure_output_binding(db: AsyncSession, node: Node, target_track_id, target_step: int, is_move: bool = False) -> None:
    """A materialized output (Node.created_by_node_id set) stays in its
    creator's OWN output column (creator.step_index + 1), at the creator's row
    or BELOW it -- i.e. anywhere in the creator's output area, wherever the
    user drags it.

    It is NOT capped to a narrow max(image slots, 1 + spawned) span: the
    rendered card span follows its outputs (core/grid_layout.py), so any row in
    the output column below the creator is a legitimate spot; the old cap
    rejected pulling a bug-flung output back toward its creator (2026-07-22).

    And the rule ONLY applies to an output that's CURRENTLY in a valid spot
    (is_move only): if it's already OUT of its creator's area (something
    upstream misplaced it -- a worker quirk, an old bug), the user dragging it
    is trying to FIX that, so any target is allowed -- don't trap a broken node
    with the tidiness rule meant for a good one (2026-07-23).

    A node with no creator (manual upload, "+ asset", RefAsset) is unconstrained;
    a locked creator (collapsed chain, _is_locked) waives the rule entirely
    since it no longer renders a card to stay under. is_move=False (create) has
    no prior position, so it's validated as-is."""
    if node.created_by_node_id is None:
        return
    creator = await db.get(Node, node.created_by_node_id)
    if creator is None:
        return
    if await _is_locked(db, creator.id):
        return
    creator_track = await db.get(Track, creator.track_id)
    if creator_track is None:
        return
    ordered = await ordered_tracks(db, *scope_of(creator_track))
    pos = {t.id: i for i, t in enumerate(ordered)}
    creator_pos = pos.get(creator_track.id)
    if creator_pos is None:
        return

    # Already misplaced? Then this move is the user fixing it -- allow anywhere.
    if is_move:
        cur_pos = pos.get(node.track_id)
        currently_ok = node.step_index == creator.step_index + 1 and cur_pos is not None and cur_pos >= creator_pos
        if not currently_ok:
            return

    denied = HTTPException(409, "A workflow output can only move within its creator's output column, at or below it.")
    if target_step != creator.step_index + 1:
        raise denied
    target_track = await db.get(Track, target_track_id)
    if target_track is None:
        raise denied
    target_pos = pos.get(target_track.id)
    if target_pos is None or target_pos < creator_pos:
        raise denied


async def _ensure_same_scope(db: AsyncSession, node: Node, target_track_id, target_step: int) -> None:
    """Guard cross-dashboard moves on PATCH /api/nodes/{id}.

    Regular nodes stay in the grid scope they already live in: positions
    (row order, step_index, row-spans, output binding) only mean anything
    within one dashboard, so relocating a single node across scopes would
    silently strand its creator/output relationships.

    Container pointers (`asset.subgraph`, `subgraph_dashboard_id` set) are the
    safe exception: they carry no creator/output binding and own no Asset rows
    directly, so moving one into another container in the same project is
    lossless restructuring (even for human-created containers). The only
    structural hazard is moving a container's *owner* pointer inside itself
    or inside a container reachable only through it, which would detach the
    ownership tree from the main grid -- guarded by _owner_chain_reaches_root.
    """
    if target_track_id == node.track_id:
        return
    current = await db.get(Track, node.track_id)
    target = await db.get(Track, target_track_id)
    if target is None:
        raise HTTPException(404, "Track not found")
    if current is not None and current.dashboard_id == target.dashboard_id:
        return
    if node.subgraph_dashboard_id is None:
        raise HTTPException(409, "A node can't be moved into a different dashboard.")
    if current is None or current.project_id != target.project_id:
        raise HTTPException(409, "A container pointer can only move within the same project.")
    if node.created_by_node_id is not None:
        raise HTTPException(409, "A workflow's own output can't be moved into a different dashboard.")
    target_start_kind = await scope_start_kind(db, target.project_id, target.dashboard_id)
    if target_start_kind is not None and _kind_for_step(target_start_kind, target_step) != NodeKind.asset:
        raise HTTPException(409, "That column holds workflow cells -- a container pointer needs an asset column.")
    dashboard = await db.get(Dashboard, node.subgraph_dashboard_id)
    if dashboard is not None and dashboard.owner_node_id == node.id:
        if not await _owner_chain_reaches_root(db, target.dashboard_id, forbidden_id=node.subgraph_dashboard_id):
            raise HTTPException(
                409,
                "That container can't be moved inside itself or inside a container reachable only through it -- that would cut it off from the main grid.",
            )
    if target_start_kind is None:
        await set_scope_start_kind(
            db, target.project_id, target.dashboard_id, NodeKind.asset if target_step % 2 == 0 else NodeKind.workflow
        )


async def _is_locked(db: AsyncSession, node_id) -> bool:
    """True once a node is part of a collapsed chain -- either it's the
    creator of some collapsed asset or that asset's collapse target (see
    db/models.py's Node.collapse_target_id docstring)."""
    result = await db.execute(
        select(Node.id).where(
            Node.kind == NodeKind.asset,
            Node.collapse_target_id.isnot(None),
            or_(Node.created_by_node_id == node_id, Node.collapse_target_id == node_id),
        )
    )
    return result.first() is not None


async def _reject_if_locked(db: AsyncSession, node: Node) -> None:
    """No generate/reroll/discard once a workflow node is locked (see
    _is_locked) -- collapsing is meant for finished history the user doesn't
    intend to touch again, so this is enforced here, not just by hiding the
    buttons in NodeCell.tsx."""
    if await _is_locked(db, node.id):
        raise HTTPException(409, "This node is part of a collapsed chain -- expand it first before regenerating.")


# A column index no real node ever uses -- a scratch parking spot so a
# two-node position swap never makes the (track, step) unique index (migration
# 0011) see a transient duplicate mid-swap.
_PARK_STEP = 1_000_000


async def _node_at(db: AsyncSession, track_id, step_index: int) -> Node | None:
    result = await db.execute(
        select(Node).where(Node.track_id == track_id, Node.step_index == step_index, Node.status != NodeStatus.discarded)
    )
    return result.scalars().first()


async def _actual_span(db: AsyncSession, node: Node, ordered: list[Track], pos: dict) -> int:
    """This workflow node's real row-span, computed authoritatively here (no
    longer mirrored on the client): desired = max(image/file input slots,
    1 + spawned tracks), capped at the first row below whose own column is
    already taken. Same formula as worker/tasks.py's _actual_row_span."""
    effective = await resolve_effective_template(db, node)
    spawned_result = await db.execute(select(func.count()).select_from(Track).where(Track.spawned_from_node_id == node.id))
    spawned_count = spawned_result.scalar_one()
    desired = max(slot_count(effective.param_schema if effective else {}), 1 + spawned_count, 1)
    start = pos.get(node.track_id)
    if start is None or desired <= 1:
        return 1
    span = 1
    while span < desired and start + span < len(ordered):
        if await _node_at(db, ordered[start + span].id, node.step_index) is not None:
            break
        span += 1
    return span


async def _ensure_rows_up_to(db: AsyncSession, workflow_node: Node, desired: int) -> None:
    """For each offset 1..desired-1 below workflow_node's own row: if a track
    already sits there with this workflow's own column free, it's fine;
    otherwise splice a fresh empty track in at that position -- unless doing
    so would tear some OTHER workflow's span apart (then stop, best-effort).
    Idempotent: re-running when the rows already exist splices nothing. Does
    not commit -- the caller does.

    Shared by ensure_span_rows (seeding a fresh node's initial visible span)
    and recompute_span (growing visible_slot_count back up later) -- both are
    "make sure this many rows physically exist", the only difference is what
    `desired` gets computed from."""
    if desired <= 1:
        return
    home = await db.get(Track, workflow_node.track_id)
    if home is None:
        return
    project_id = home.project_id
    # A span grows inside the dashboard the workflow already lives in -- rows
    # added here must join that same scope, never the project's main grid.
    dashboard_id = home.dashboard_id
    step = workflow_node.step_index

    offset = 1
    while offset < desired:
        ordered = await ordered_tracks(db, project_id, dashboard_id)
        pos = {t.id: i for i, t in enumerate(ordered)}
        start = pos.get(workflow_node.track_id)
        if start is None:
            return
        target = start + offset
        if target < len(ordered):
            occupant = await _node_at(db, ordered[target].id, step)
            if occupant is None:
                offset += 1
                continue
            # Blocked: a fresh row must go in at `target`. Refuse only if that
            # shift would split an unrelated workflow's span (excluding this
            # one, whose span we're deliberately growing).
            if await _splice_after_would_split_a_span(db, project_id, target - 1, ordered, pos, exclude_node_id=workflow_node.id):
                return
        anchor = ordered[target - 1] if 0 <= target - 1 < len(ordered) else ordered[-1]
        new_track = Track(project_id=project_id, dashboard_id=dashboard_id)
        db.add(new_track)
        await db.flush()
        await splice_after(db, project_id, new_track, anchor, dashboard_id=dashboard_id)
        await db.flush()
        offset += 1


async def ensure_span_rows(db: AsyncSession, workflow_node: Node) -> None:
    """Imperative backend growth (replaces Grid.tsx's reactive auto-expand
    useEffect): make sure the rows a freshly (re)assigned workflow needs right
    now actually exist as tracks right below it. Called when a workflow's
    template is assigned/changed (create/update_node).

    Node.visible_slot_count is the authoritative reservation target for
    OPTIONAL image/file slots as of 2026-09-26 (see grid_layout.py's
    compute_layout docstring for why) -- so this only splices up to
    required_count + filled_optional_count + 1 spare, not the template's full
    declared max: a fresh node with e.g. 10 optional slots (Qwen Image 2.1
    Edit) gets only the 2-3 rows it's actually going to show, not all 10.
    Growing further later (recompute_span, the "⤢" button) reuses
    _ensure_rows_up_to the same way. Spawned-track count is a separate,
    unrelated reservation need (candidate-picker tracks) and stays uncapped by
    the optional-slot logic. If visible_slot_count was already seeded (not
    None -- e.g. re-running this on a node that already has one), it's left
    alone; only a fresh/reset (None) one gets seeded here."""
    effective = await resolve_effective_template(db, workflow_node)
    if effective is None:
        return
    spawned = await db.execute(select(func.count()).select_from(Track).where(Track.spawned_from_node_id == workflow_node.id))
    spawned_count = spawned.scalar_one()
    max_slots = slot_count(effective.param_schema)
    if workflow_node.visible_slot_count is None:
        required_count, filled_optional = await _count_filled_optional_slots(db, workflow_node, effective.param_schema)
        if max_slots > required_count:
            workflow_node.visible_slot_count = min(max_slots, max(required_count + filled_optional + 1, required_count, 1))
    target = max(workflow_node.visible_slot_count or 1, 1 + spawned_count, 1)
    await _ensure_rows_up_to(db, workflow_node, target)


async def _count_filled_optional_slots(db: AsyncSession, node: Node, param_schema: dict) -> tuple[int, int]:
    """(required_slot_count, filled_optional_slot_count) for one workflow
    node, resolved the same way generation does (_asset_at_cell_index /
    explicit_ref_asset) -- an optional slot with no Node.inputs entry yet
    still defaults to reading its own row offset (see resolve_node_inputs's
    own comment on this), so "filled" has to mean "resolves to a real asset
    right now", not "has an explicit inputs[i] entry"."""
    fields = slot_fields(param_schema)
    required_count = sum(1 for f in fields if f.get("required", True))
    filled_optional = 0
    for i, f in enumerate(fields):
        if f.get("required", True):
            continue
        ref = node.inputs[i] if i < len(node.inputs or []) else {"type": "cell_index", "index": i}
        ref_type = ref.get("type")
        if ref_type == "cell_index":
            idx = ref.get("index")
            asset = await _asset_at_cell_index(db, node, idx) if idx is not None else None
        elif ref_type == "explicit":
            asset = await explicit_ref_asset(db, ref)
        else:
            asset = None
        if asset is not None:
            filled_optional += 1
    return required_count, filled_optional


@router.post("/{node_id}/recompute-span", response_model=NodeRead)
async def recompute_span(node_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Manually recomputes Node.visible_slot_count -- the reservation target
    for this node's OPTIONAL image/file slots (see the column's own docstring
    in db/models.py and grid_layout.py's compute_layout). Deliberately a
    user-triggered action (the "⤢" button), not something that runs
    automatically off a move/fill event: the "no reactive span effects"
    incident this project already had was exactly a value derived reactively
    from grid state that itself fed back into a fix-up mutation. Idempotent
    and safe to call anytime -- it only ever recomputes from the current, real
    fill state.

    As of 2026-09-26 this can GROW the reservation, not just relabel a
    cosmetic cap: since a node with unfilled optional slots no longer keeps
    every row pre-reserved (only its current visible_slot_count does), growing
    back into a row that's since been reclaimed by something else needs to
    make a fresh one -- _ensure_rows_up_to (shared with ensure_span_rows)
    reuses/splices exactly like a fresh node's initial rows do, never
    stealing whatever now legitimately occupies a since-freed cell. Shrinking
    stays a pure number decrease -- no track is ever deleted here, it's simply
    no longer reserved."""
    node = await db.get(Node, node_id)
    if node is None or node.kind != NodeKind.workflow:
        raise HTTPException(404, "Workflow node not found")
    effective = await resolve_effective_template(db, node)
    if effective is None:
        raise HTTPException(400, "Node has no template assigned yet")
    max_slots = slot_count(effective.param_schema)
    required_count, filled_optional = await _count_filled_optional_slots(db, node, effective.param_schema)
    new_count = min(max_slots, max(required_count + filled_optional + 1, required_count, 1))
    if new_count > (node.visible_slot_count or 1):
        await _ensure_rows_up_to(db, node, new_count)
    node.visible_slot_count = new_count
    await db.commit()
    await db.refresh(node)
    await _broadcast(db, node.track_id, {"type": "grid_changed"})
    return node


async def _move_asset(db: AsyncSession, node: Node, ordered: list[Track], target_row: int, target_step: int) -> None:
    target_track = ordered[target_row]
    occupant = await _node_at(db, target_track.id, target_step)
    if occupant is not None and occupant.id != node.id:
        if occupant.kind != NodeKind.asset:
            raise HTTPException(409, "Can't swap with that cell.")
        old_track_id, old_step = node.track_id, node.step_index
        # Both nodes must land in a spot allowed for them (an output stays in
        # its creator's output column, at or below it -- see _ensure_output_binding).
        await _ensure_output_binding(db, node, target_track.id, target_step, is_move=True)
        await _ensure_output_binding(db, occupant, old_track_id, old_step, is_move=True)
        # Swap through a scratch column so the (track, step) unique index never
        # sees a transient duplicate.
        node.step_index = _PARK_STEP
        await db.flush()
        occupant.track_id, occupant.step_index = old_track_id, old_step
        await db.flush()
        node.track_id, node.step_index = target_track.id, target_step
        await db.flush()
    else:
        await _ensure_slot_free(db, target_track.id, target_step, exclude_node_id=node.id)
        await _ensure_output_binding(db, node, target_track.id, target_step, is_move=True)
        node.track_id, node.step_index = target_track.id, target_step
    await db.commit()


async def _move_workflow(db: AsyncSession, node: Node, ordered: list[Track], pos: dict, target_row: int, target_step: int) -> None:
    cur_row = pos[node.track_id]
    cur_step = node.step_index
    row_delta = target_row - cur_row
    step_delta = target_step - cur_step
    if step_delta % 2 != 0:
        raise HTTPException(409, "A workflow node can only move left/right in even column steps (keeps the asset/workflow column pattern intact).")

    span = await _actual_span(db, node, ordered, pos)
    # Everything currently aligned to this workflow's span (its input column
    # step-1 and output column step+1) rides along by the same delta.
    dependents: list[Node] = []
    for r in range(cur_row, cur_row + span):
        for step in (cur_step - 1, cur_step + 1):
            if step < 0:
                continue
            n = await _node_at(db, ordered[r].id, step)
            if n is not None and n.id != node.id:
                dependents.append(n)

    moves = [(node, target_row, target_step)]
    for d in dependents:
        moves.append((d, pos[d.track_id] + row_delta, d.step_index + step_delta))
    moving_ids = {m[0].id for m in moves}

    # Every landing cell must be on the grid and free of any non-mover. No
    # auto-insert-to-make-room here (yet) -- a clear 409 beats a surprise shove.
    for _n, tr, ts in moves:
        if not (0 <= tr < len(ordered)) or ts < 0:
            raise HTTPException(409, "That move would land a cell off the grid.")
        occ = await _node_at(db, ordered[tr].id, ts)
        if occ is not None and occ.id not in moving_ids:
            raise HTTPException(409, "Target area is occupied -- drop onto an empty area, or clear it first.")

    # Apply furthest-along-the-shift-first so each target is already vacated by
    # the time its own write runs, flushing after each so the (track, step)
    # unique index sees them one at a time in this safe order.
    def sort_key(m):
        n = m[0]
        return -(pos[n.track_id] * row_delta + n.step_index * step_delta)

    for n, tr, ts in sorted(moves, key=sort_key):
        n.track_id = ordered[tr].id
        n.step_index = ts
        await db.flush()
    await db.commit()


@router.post("/{node_id}/move", response_model=list[NodeRead])
async def move_node(node_id: uuid.UUID, payload: NodeMove, db: AsyncSession = Depends(get_db)):
    """Backend-authoritative node move. The client sends only the intent (which
    grid cell the user dropped onto); ALL placement logic lives here -- resolve
    the target row from the project's track order, validate output-binding /
    slot rules, carry a workflow node's dependents along, and reject (409) if
    the target isn't free. The client re-fetches the authoritative layout
    after; it does no placement math of its own anymore."""
    node = await db.get(Node, node_id)
    if not node:
        raise HTTPException(404, "Node not found")
    home = await db.get(Track, node.track_id)
    if home is None:
        raise HTTPException(409, "Node has no track.")
    ordered = await ordered_tracks(db, *scope_of(home))
    pos = {t.id: i for i, t in enumerate(ordered)}
    cur_row = pos.get(node.track_id)
    if cur_row is None:
        raise HTTPException(409, "Node's track is not in the project order.")
    if payload.target_row == cur_row and payload.target_step == node.step_index:
        return [node]
    if not (0 <= payload.target_row < len(ordered)) or payload.target_step < 0:
        raise HTTPException(409, "Target cell is off the grid.")

    if node.kind == NodeKind.asset:
        await _move_asset(db, node, ordered, payload.target_row, payload.target_step)
    else:
        await _move_workflow(db, node, ordered, pos, payload.target_row, payload.target_step)

    await db.refresh(node)
    return [node]


async def _pick_candidate(db: AsyncSession, picker: Node, kept: Asset) -> Node | None:
    """The whole candidate fork, server-side (ports Grid.tsx's onSelectCandidate):
    settle `kept` in the picker's own cell as a fresh asset.single node, and
    relocate the picker (still holding the remaining candidates) to a reused
    empty row inside the producing workflow's span, or a freshly spliced spawned
    track. Returns the relocated picker, or None if `kept` was the sole
    remaining candidate (then the picker is just settled in place). Does not
    commit.

    Deliberately does NOT create the empty workflow cell that would continue the
    pipeline at the settled asset's step+1 (an _ensure_next_workflow_step helper
    used to, on both branches). Settling a candidate says nothing about whether
    that line continues at all -- most of the time it doesn't, and the
    template-less "(choose template)" cell it left behind just had to be deleted
    by hand. Every asset cell whose next column is free already offers its own
    "+ step" button (Grid.tsx's assetNextStepCells), so continuing a line is one
    click whenever it's actually wanted."""
    result = await db.execute(select(Asset).where(Asset.node_id == picker.id))
    others = [a for a in result.scalars().all() if a.id != kept.id]

    original_track_id = picker.track_id
    original_step = picker.step_index

    if not others:
        picker.node_type = SingleAssetNode.node_type
        await db.flush()
        return None

    home = await db.get(Track, original_track_id)
    project_id = home.project_id
    # A spawned candidate line belongs to the same dashboard as the picker it
    # branched off, never to the project's main grid.
    dashboard_id = home.dashboard_id
    ordered = await ordered_tracks(db, project_id, dashboard_id)
    pos = {t.id: i for i, t in enumerate(ordered)}
    original_row = pos.get(original_track_id, 0)

    preceding = await _node_at(db, original_track_id, original_step - 1) if original_step >= 1 else None
    if preceding is not None and preceding.kind != NodeKind.workflow:
        preceding = None
    # Attribute the branch to whatever produced these candidates, not the picker
    # itself: the preceding workflow, else (a cascade's intermediate picker) the
    # cause its own track was already spawned from, else itself.
    cause_node_id = preceding.id if preceding is not None else (home.spawned_from_node_id or picker.id)

    # Where the leftover picker goes: prefer a row that already exists and is
    # already free over ever spawning a fresh track, checked in exactly the
    # priority _locate_output_row already walks in (it's the same search
    # _claim_new_output_cell uses to place a workflow's output in the first
    # place) -- (1) a free cell already inside the producer's own achieved
    # span, (2) the next row down whose own column is simply unblocked (a
    # real track that isn't part of the span yet only because nothing had
    # claimed it), reused with no new track at all, (3) only once neither
    # exists, splice one in right there -- never a proactive resize-by-one
    # (that was the reactive auto-expand effect that caused runaway track
    # growth, feedback_no_reactive_span_effects). Only applies with a genuine
    # workflow producer to search a column for; a cascade off another picker
    # (cause_node_id falling back to home.spawned_from_node_id/picker.id
    # below) has no output column of its own, so it keeps the old placement
    # straight away. Either way, settling on a candidate must never just
    # refuse -- these already exist and already cost real compute, unlike a
    # generation that hasn't run yet -- so _locate_output_row's own refusal
    # (splicing (3) would split some unrelated node's span apart) falls
    # through to that same old unconditional insert-after-the-producer's-
    # lowest-output placement below instead of surfacing as an error
    # (2026-08-14: an earlier version of this surfaced it as a 409, which
    # made picking fail far too often to be usable).
    producer = await db.get(Node, picker.created_by_node_id) if picker.created_by_node_id else preceding
    target_track = None
    if producer is not None and producer.kind == NodeKind.workflow:
        try:
            target_track = await _locate_output_row(db, producer, materialize=True)
        except RuntimeError:
            # Neither a reuse nor a safe splice was possible -- unlike a
            # fresh generation (which can just not be dispatched), these
            # candidates already exist and already cost real compute, so
            # settling on one must always succeed. Fall through to the old
            # unconditional placement below instead of refusing the pick.
            target_track = None

    if target_track is not None:
        target_track.spawned_from_node_id = cause_node_id
        target_track.spawned_from_output_id = kept.id
    else:
        insert_after = original_row
        if producer is not None:
            ppos = pos.get(producer.track_id)
            if ppos is not None:
                insert_after = ppos
                result = await db.execute(
                    select(Node).where(Node.created_by_node_id == producer.id, Node.status != NodeStatus.discarded)
                )
                for out in result.scalars().all():
                    opos = pos.get(out.track_id)
                    if opos is not None and opos > insert_after:
                        insert_after = opos

        target_track = Track(
            project_id=project_id,
            dashboard_id=dashboard_id,
            spawned_from_node_id=cause_node_id,
            spawned_from_output_id=kept.id,
        )
        db.add(target_track)
        await db.flush()
        anchor = ordered[insert_after] if 0 <= insert_after < len(ordered) else (ordered[-1] if ordered else None)
        await splice_after(db, project_id, target_track, anchor, dashboard_id=dashboard_id)
        await db.flush()

    picker.track_id = target_track.id
    await db.flush()

    # The settled node takes over the picker's EXACT cell -- the picker was
    # placed there by the worker (_locate_output_row, which can legitimately
    # place an output beyond the creator's input-slot span, unlike the stricter
    # _ensure_output_binding used for MOVES). So it's not re-validated here: a
    # node replacing another at the same cell is valid wherever that cell
    # already was (this is what made pick silently 409 when the worker had put
    # the picker one row past the creator's span -- 2026-07-22).
    settled = Node(
        track_id=original_track_id,
        step_index=original_step,
        kind=NodeKind.asset,
        node_type="asset.single",
        created_by_node_id=picker.created_by_node_id,
        status=NodeStatus.done,
        is_agent_created=picker.is_agent_created,
    )
    db.add(settled)
    await db.flush()
    kept.node_id = settled.id
    await db.flush()

    # Spawning this leftover picker grew the producing workflow's span (its
    # desired = 1 + spawned tracks) -- materialize the rows so its card
    # actually stretches to reach the new spawned track. This is the imperative
    # replacement for the old reactive auto-expand effect, at the mutation that
    # changes the span (a candidate fork), same as template assignment.
    cause_workflow = await db.get(Node, cause_node_id)
    if cause_workflow is not None and cause_workflow.kind == NodeKind.workflow:
        await ensure_span_rows(db, cause_workflow)
    return picker


@router.post("/{node_id}/pick-candidate", response_model=NodeRead)
async def pick_candidate(node_id: uuid.UUID, payload: PickCandidate, db: AsyncSession = Depends(get_db)):
    """Keep one candidate, fork the rest onto their own line -- backend owns the
    whole reshuffle atomically (see _pick_candidate). The client just names the
    kept asset and re-fetches the layout."""
    picker = await db.get(Node, node_id)
    if not picker:
        raise HTTPException(404, "Node not found")
    if picker.kind != NodeKind.asset:
        raise HTTPException(400, "Only an asset picker node can settle a candidate")
    kept = await db.get(Asset, payload.kept_asset_id)
    if kept is None or kept.node_id != picker.id:
        raise HTTPException(400, "That asset isn't one of this picker's candidates")
    # _pick_candidate never raises RuntimeError -- it absorbs
    # _locate_output_row's refusal itself and falls back to the old
    # unconditional placement, since a pick (unlike a fresh generation) must
    # always be able to succeed.
    await _pick_candidate(db, picker, kept)
    await db.commit()
    await db.refresh(picker)
    return picker


@router.post("/{node_id}/pick-all-candidates", status_code=204)
async def pick_all_candidates(node_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Cascade every remaining candidate into its own line (the "Select all"
    action) -- repeatedly settle the oldest asset and follow the leftover
    picker, all in one transaction."""
    picker = await db.get(Node, node_id)
    if not picker:
        raise HTTPException(404, "Node not found")
    if picker.kind != NodeKind.asset:
        raise HTTPException(400, "Only an asset picker node can settle candidates")
    while True:
        result = await db.execute(select(Asset).where(Asset.node_id == picker.id).order_by(Asset.created_at))
        assets = list(result.scalars().all())
        if not assets:
            break
        leftover = await _pick_candidate(db, picker, assets[0])
        if leftover is None:
            break
        picker = leftover
    await db.commit()


async def _unmark_referenced_source(db: AsyncSession, ref: Node) -> None:
    """The person pointing a reference at an agent's picture is them adopting
    it: drop the agent mark so the agent can no longer delete it from under
    the reference (see delete_node's require_agent_created)."""
    for inp in ref.inputs or []:
        if not isinstance(inp, dict) or inp.get("type") != "explicit":
            continue
        source_id = inp.get("node_id")
        if not source_id and inp.get("output_id"):
            asset = await db.get(Asset, uuid.UUID(str(inp["output_id"])))
            source_id = asset.node_id if asset else None
        source = await db.get(Node, uuid.UUID(str(source_id))) if source_id else None
        if source is not None:
            source.is_agent_created = False


async def _reject_unknown_params(db: AsyncSession, node: Node, params: dict, existing: dict | None = None) -> None:
    """Agent calls only: an agent guesses field names, and an ignored guess ran
    with the defaults and reported "done". The page writes what its own forms
    declare, so it isn't held to this (old nodes may carry leftovers)."""
    effective = await resolve_effective_template(db, node)
    if effective is None:
        return
    unknown = unknown_param_keys(effective, params, existing)
    if unknown:
        fields = ", ".join(f"{f['name']} ({f.get('type')})" for f in effective.param_schema.get("fields", []))
        raise HTTPException(422, f"Unknown params for {node.node_type}: {', '.join(unknown)}. Its fields are: {fields or 'none'}.")


async def _drop_baked_params(db: AsyncSession, node: Node) -> None:
    """The page seeds a node with all of its type's defaults, baked pictures
    included (see drop_baked_params) -- they are not kept on the node."""
    effective = await resolve_effective_template(db, node)
    if effective is not None:
        node.params = drop_baked_params(effective.param_schema, node.params)


@router.post("", response_model=NodeRead, status_code=201)
async def create_node(payload: NodeCreate, request: Request, db: AsyncSession = Depends(get_db)):
    """Column kind (asset/workflow) is a per-scope pattern, not a free choice
    per node: only the very first node created in a given grid scope picks it
    (via payload.kind); every node after that gets its kind computed from its
    step_index's position in the alternating pattern, regardless of what the
    client sent. "Scope" is the project's main grid or one sub-dashboard --
    each has its own origin, so a sub-dashboard may start on a different kind
    than the graph pointing at it."""
    track = await db.get(Track, payload.track_id)
    if not track:
        raise HTTPException(404, "Track not found")

    await _ensure_slot_free(db, payload.track_id, payload.step_index)

    start_kind = await scope_start_kind(db, track.project_id, track.dashboard_id)
    if start_kind is None:
        start_kind = payload.kind if payload.step_index % 2 == 0 else _opposite_kind(payload.kind)
        await set_scope_start_kind(db, track.project_id, track.dashboard_id, start_kind)
    resolved_kind = _kind_for_step(start_kind, payload.step_index)

    if (payload.node_type or "").startswith("native.tripo_") and resolved_kind != NodeKind.workflow:
        raise HTTPException(422, "Choose a workflow column for Tripo")

    data = payload.model_dump(mode="json")
    data["kind"] = resolved_kind
    by_agent = request.headers.get(AGENT_ACTOR_HEADER) == "agent"
    data["is_agent_created"] = by_agent
    node = Node(**data)
    if by_agent and node.params:
        await _reject_unknown_params(db, node, node.params)
    await _drop_baked_params(db, node)
    if not by_agent and node.node_type == "asset.refasset":
        await _unmark_referenced_source(db, node)
    if node.created_by_node_id is not None:
        await _ensure_output_binding(db, node, payload.track_id, payload.step_index)
    db.add(node)
    await db.flush()
    # A workflow created already carrying a template needs its input-slot rows
    # materialized too (see ensure_span_rows) -- same as the update path.
    if node.kind == NodeKind.workflow and node.node_type:
        # Refresh first: `data` came from payload.model_dump(mode="json"), so
        # node.track_id is still a plain str (the JSON form), not the
        # uuid.UUID every OTHER caller of ensure_span_rows hands it (they all
        # load their node via db.get, which deserializes it properly).
        # _ensure_rows_up_to's `pos.get(workflow_node.track_id)` looks it up
        # in a dict keyed by real UUID objects (from a fresh ordered_tracks()
        # query) -- a str key silently never matches a UUID key, so this
        # returned None and splicing silently no-opped for every node created
        # via this endpoint with its template already set (e.g. MCP's
        # create_node, or any workflow node created with node_type in the
        # same POST rather than assigned afterwards via PATCH). Pre-existing
        # bug, same in the old uncapped-splice code -- found 2026-09-26 while
        # testing this exact path for the visible_slot_count change above.
        await db.refresh(node)
        await ensure_span_rows(db, node)
    await db.commit()
    await db.refresh(node)
    await _broadcast(db, node.track_id, _node_event(node.id, node.status))
    return node


@router.post("/exist")
async def nodes_exist(payload: dict, db: AsyncSession = Depends(get_db)):
    """What are these ids -- a grid node, a dashboard, a project? The chat uses
    it to turn ids found in message text into links (an id there may as well be
    an asset or a chat, which stay plain text). Returns {id: kind} for the known."""
    ids: list[uuid.UUID] = []
    for raw in (payload.get("ids") or [])[:200]:
        try:
            ids.append(uuid.UUID(str(raw)))
        except ValueError:
            pass
    kinds: dict[str, str] = {}
    if ids:
        for model, kind in ((Node, "node"), (Dashboard, "dashboard"), (Project, "project")):
            rows = await db.execute(select(model.id).where(model.id.in_(ids)))
            for r in rows.scalars():
                kinds[str(r)] = kind
    return {"kinds": kinds}


@router.get("/{node_id}/location")
async def get_node_location(node_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Where a node lives -- project and grid scope -- so a link to it (from a
    chat message) can open the right project/dashboard before scrolling to it."""
    node = await db.get(Node, node_id)
    if not node:
        raise HTTPException(404, "Node not found")
    track = await db.get(Track, node.track_id)
    dashboard = await db.get(Dashboard, track.dashboard_id) if track.dashboard_id else None
    return {
        "node_id": str(node.id),
        "project_id": str(track.project_id),
        "dashboard_id": str(track.dashboard_id) if track.dashboard_id else None,
        "dashboard_name": dashboard.name if dashboard else None,
    }


@router.get("/{node_id}", response_model=NodeRead)
async def get_node(node_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    node = await db.get(Node, node_id)
    if not node:
        raise HTTPException(404, "Node not found")
    return node


@router.patch("/{node_id}", response_model=NodeRead)
async def update_node(node_id: uuid.UUID, payload: NodeUpdate, request: Request, db: AsyncSession = Depends(get_db)):
    node = await db.get(Node, node_id)
    if not node:
        raise HTTPException(404, "Node not found")

    if payload.track_id is not None or payload.step_index is not None:
        target_track_id = payload.track_id if payload.track_id is not None else node.track_id
        target_step = payload.step_index if payload.step_index is not None else node.step_index
        await _ensure_slot_free(db, target_track_id, target_step, exclude_node_id=node.id)
        await _ensure_same_scope(db, node, target_track_id, target_step)
        await _ensure_output_binding(db, node, target_track_id, target_step, is_move=True)

    data = payload.model_dump(mode="json", exclude_unset=True)
    if "node_type" in data and data["node_type"] != node.node_type and node.kind == NodeKind.asset:
        # Only meant for converting a still-empty asset cell in place (e.g.
        # the "з референсів"/"вставити реф" buttons on a freshly created
        # asset.single cell -- see NodeCell.tsx) -- switching a node_type
        # that already owns real Asset rows away from ownership (e.g. to
        # asset.refasset) would leave those rows orphaned: still on disk,
        # still in the DB, but no longer reachable through this node (its
        # `face` now resolves through inputs instead), and never GC'd since
        # storage_gc only walks assets a live node still references.
        old_backend = ASSET_NODE_TYPES.get(node.node_type or "")
        if old_backend is not None and old_backend.owns_assets:
            has_assets = (await db.execute(select(Asset.id).where(Asset.node_id == node.id).limit(1))).first()
            if has_assets:
                raise HTTPException(409, "This cell already owns generated assets -- can't convert it into a reference.")
    previous_params = dict(node.params or {})
    previous_type = node.node_type
    for field, value in data.items():
        setattr(node, field, value)
    if data.get("params") and (request.headers.get(AGENT_ACTOR_HEADER) or "").lower() == "agent":
        # Leftover keys are only excused while the node keeps its type.
        await _reject_unknown_params(db, node, data["params"], previous_params if node.node_type == previous_type else None)
    if "params" in data or "node_type" in data:
        await _drop_baked_params(db, node)
    if data.get("is_agent_created") is False and node.kind == NodeKind.workflow:
        # Adopting a workflow adopts what it generated -- otherwise the agent
        # stays unable to delete the workflow over an output nobody can tell
        # is still marked.
        for out in await own_output_nodes(db, node.id):
            out.is_agent_created = False
    if "node_type" in data:
        # Template (re)assigned -- materialize the input-slot rows this
        # workflow now needs, right below it (see ensure_span_rows). Replaces
        # the frontend's reactive auto-expand effect.
        if node.kind == NodeKind.workflow:
            # A carried-over visible_slot_count would belong to the OLD
            # template's slot layout (a different declared max, different
            # required count) -- null it out so ensure_span_rows reseeds a
            # fresh minimal default for the newly assigned one.
            node.visible_slot_count = None
            await ensure_span_rows(db, node)
    await db.commit()
    await db.refresh(node)
    await _broadcast(db, node.track_id, {"type": "grid_changed"})
    return node


@router.delete("/{node_id}", status_code=204)
async def delete_node(
    node_id: uuid.UUID,
    require_agent_created: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """Deletes this one node -- an asset node never cascades to anything
    else, not even something sitting after it in the same track: in the
    row-span paradigm, inputs/outputs are addressed by
    Node.created_by_node_id / cell_index, not by "whatever's next in this
    track", so nothing genuinely depends on a plain asset that way anymore
    (2026-07-21 incident: deleting an asset in column 0 also deleted an
    unrelated, later asset the user had separately placed in column 2 of the
    same track, purely because it came after it positionally -- the old
    step_index >= this one sweep below didn't check kind or any real
    relationship at all).

    A workflow node DOES cascade, but only to its own VERIFIED outputs
    (Node.created_by_node_id == this node's id, see worker/tasks.py's
    own_output_nodes, which finds them regardless of which track they
    actually live in) -- never to whatever else happens to sit after it
    positionally.

    Deliberately does NOT touch any sibling spawned track. A previous version
    "promoted" a leftover-candidate sibling track into the freed-up slot by
    re-parenting all its nodes into this node's track and deleting the sibling
    track -- but that re-parent skipped the (track_id, step_index) uniqueness
    guard _ensure_slot_free enforces everywhere else, so if the sibling had
    any downstream content in a column this track already occupied, two live
    nodes collided in one cell (one then silently unreachable in the grid),
    and the sibling track deletion risked cascading its own nodes away. Both
    are real data-loss paths, and the convenience never justified them: the
    leftover branch simply stays where it is now, exactly as the user left it.
    """
    node = await db.get(Node, node_id)
    if not node:
        raise HTTPException(404, "Node not found")

    if require_agent_created and not node.is_agent_created:
        raise HTTPException(
            403,
            "Cannot delete node: it is not marked as agent-created (the user may have verified/unmarked it or created it manually).",
        )

    # A smart pointer may be the only way back to a sub-dashboard -- refuse, or
    # auto-promote another pointer, before anything is actually removed.
    await enforce_pointer_deletion(db, node)

    nodes_to_delete = [node]
    if node.kind == NodeKind.workflow:
        outputs = await own_output_nodes(db, node.id)
        if require_agent_created:
            for out in outputs:
                if not out.is_agent_created:
                    raise HTTPException(
                        403,
                        f"Cannot delete workflow node: its output node {out.id} was verified/unmarked by the user.",
                    )
        nodes_to_delete.extend(outputs)

    node_ids = [n.id for n in nodes_to_delete]
    track_id = node.track_id

    if node_ids:
        result = await db.execute(select(Asset).where(Asset.node_id.in_(node_ids)))
        storage = get_storage()
        for asset in result.scalars().all():
            storage.delete_object(asset.storage_key)

    for n in nodes_to_delete:
        await db.delete(n)

    await db.commit()

    await _broadcast(db, track_id, *({"type": "node_deleted", "node_id": str(nid)} for nid in node_ids))


@router.get("/{node_id}/outputs", response_model=list[AssetRead])
async def list_node_outputs(node_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    # Each asset kind answers "what are this cell's outputs" itself
    # (AssetNodeBackend.outputs): the two pointer kinds own no Asset row, so
    # theirs is the single borrowed asset they stand for. This used to be an
    # inline `if node_type == "asset.refasset"`, which is exactly why a
    # subgraph pointer reported nothing here and couldn't be compared.
    node = await db.get(Node, node_id)
    asset_kind = resolve_asset_node(node) if node is not None else None
    if asset_kind is not None:
        assets = await asset_kind.outputs(db, node)
    else:
        result = await db.execute(select(Asset).where(Asset.node_id == node_id).order_by(Asset.created_at))
        assets = result.scalars().all()
    out = []
    for asset in assets:
        item = to_asset_read(asset)
        out.append(item)
    return out


@router.get("/{node_id}/jobs", response_model=list[JobRead])
async def list_node_jobs(node_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Job).where(Job.node_id == node_id).order_by(Job.variant_index))
    return result.scalars().all()


@router.post("/{node_id}/upload-asset", response_model=AssetRead, status_code=201)
async def upload_asset_to_node(
    node_id: uuid.UUID,
    file: UploadFile,
    kind: str | None = Form(None),
    # A clipboard paste: the browser calls every pasted image "image.png",
    # which is no name at all, so the asset starts unnamed like a generated one.
    unnamed: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    """Manual fill for an asset-kind node (the grid's start cell) -- no
    workflow/backend involved. Can be called repeatedly to add more lines to
    the same asset cell.

    A cell that's currently a pointer (`asset.refasset`, from "+ ref
    elsewhere" or a subgraph copy's `AssetNodeBackend.copy_spec`) converts to
    a plain owned `asset.single` here rather than silently gaining an Asset
    row nothing would ever display: a refasset's face resolves through its
    "explicit" input (core/asset_types.py's `RefAssetNode.face`), never
    through `Asset.node_id` -- so without this, the uploaded picture would
    just sit there orphaned while the cell kept showing the old referenced
    image. That's exactly the stuck state a copied dashboard's source-image
    cell hit in practice (2026-09-14): `copy_dashboard` deliberately makes
    that cell a reference to the original picture (CLAUDE.md's subgraph-copy
    section), and swapping in each chart's own original is the very next
    step. API-only on purpose -- the UI's own upload control was never
    offered on a refasset cell to begin with, so there's no matching frontend
    change; this is for a caller (MCP, curl) that wants "point this cell at a
    fresh image" to just work regardless of what the cell was before.

    A subgraph pointer (`asset.subgraph`) is left alone: its face comes from
    its own nested dashboard's result, not anything a direct upload here
    could sensibly replace -- see set_dashboard_result, or upload inside the
    sub-dashboard itself.
    """
    node = await db.get(Node, node_id)
    if not node:
        raise HTTPException(404, "Node not found")
    if node.kind != NodeKind.asset:
        raise HTTPException(400, "Only asset-kind nodes accept manual uploads")
    if node.node_type == SUBGRAPH_NODE_TYPE:
        raise HTTPException(
            409, "This cell opens a sub-dashboard -- upload inside it, or use set_dashboard_result, not a direct upload here."
        )

    if node.node_type == RefAssetNode.node_type:
        node.node_type = SingleAssetNode.node_type
        node.inputs = []

    data = await file.read()
    mime_type, asset_kind = resolve_upload(data, file.content_type)
    # An explicit kind is an override for a caller that knows better than the
    # bytes do; without it the kind comes from the file itself (core/upload_type.py).
    if kind is not None:
        try:
            asset_kind = AssetKind(kind)
        except ValueError:
            raise HTTPException(400, f"Unknown asset kind: {kind}")
    storage = get_storage()
    # projects/<project_id>/nodes/<node_id>/... -- nests under the owning
    # project instead of a global nodes/ bucket, so a project's whole disk
    # footprint (board library + every cell's outputs) lives under one
    # projects/<id> subtree (2026-08-07, see core/node_path_migration.py for
    # the one-off reorg of pre-existing rows).
    track = await db.get(Track, node.track_id)
    key = await storage.put_object(data, mime_type, prefix=f"projects/{track.project_id}/nodes/{node.id}", kind=asset_kind)
    asset = Asset(node_id=node.id, storage_key=key, mime_type=mime_type, kind=asset_kind, selected=True, meta={}, name=None if unnamed else upload_name(file.filename))
    from app.core.tripo_jobs import adopt_upload
    await adopt_upload(db, asset, file.filename)
    db.add(asset)
    node.status = NodeStatus.done
    node.error = None
    await db.commit()
    await db.refresh(asset)
    item = to_asset_read(asset)
    return item


@router.post("/{node_id}/collapse", response_model=NodeRead)
async def collapse_node(node_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Folds a workflow -> asset -> workflow chain (e.g. crop then upscale)
    into one card at the first workflow's cell -- for a passthrough asset the
    user cares about the lineage of but not individually. node_id here is
    that passthrough asset's own id (the one that ends up holding
    collapse_target_id), not either workflow node's id -- see db/models.py's
    Node.collapse_target_id docstring and NodeCell.tsx's "Collapse chain"
    button on BaseAssetNodeView."""
    asset = await db.get(Node, node_id)
    if asset is None:
        raise HTTPException(404, "Node not found")
    if asset.kind != NodeKind.asset or asset.created_by_node_id is None:
        raise HTTPException(409, "Only a workflow's own materialized output asset can be collapsed")
    if asset.collapse_target_id is not None:
        raise HTTPException(409, "This asset is already collapsed")

    creator_outputs = await own_output_nodes(db, asset.created_by_node_id)
    if len(creator_outputs) != 1 or creator_outputs[0].id != asset.id:
        raise HTTPException(409, "This asset isn't the sole current output of its creator workflow")

    result = await db.execute(
        select(Node).where(
            Node.track_id == asset.track_id,
            Node.step_index == asset.step_index + 1,
            Node.kind == NodeKind.workflow,
            Node.status != NodeStatus.discarded,
        )
    )
    target = result.scalars().first()
    # InputRef serializes with every union field present (node_id/asset_id/
    # output_id/value all null for a cell_index ref) -- match by the two keys
    # that matter, not exact dict equality, or every stored ref (a superset
    # of {"type","index"}) fails this check even for the simple default case.
    slot0 = target.inputs[0] if target and target.inputs else None
    if target is None or slot0 is None or slot0.get("type") != "cell_index" or slot0.get("index") != 0:
        raise HTTPException(
            409,
            "This asset isn't consumed at slot 0 by exactly one workflow node right after it in this track -- "
            "collapse only supports that simple chain shape today.",
        )

    # Sole-input safety: nothing else in the project (e.g. a "+ ref
    # elsewhere" cell) explicitly points at this asset -- collapsing it would
    # hide something still genuinely in use elsewhere.
    track = await db.get(Track, asset.track_id)
    result = await db.execute(
        select(Node.inputs).join(Track, Track.id == Node.track_id).where(Track.project_id == track.project_id, Node.id != target.id)
    )
    for (other_inputs,) in result.all():
        for ref in other_inputs or []:
            if ref.get("type") == "explicit" and ref.get("node_id") == str(asset.id):
                raise HTTPException(
                    409,
                    "This asset is referenced elsewhere (e.g. a reference cell) -- collapsing would hide something still in use.",
                )

    # Actually vacate this asset's and target's own two columns (S+1, S+2 --
    # not just hide their rendering) by parking both past whatever this track
    # currently uses, so S+1/S+2 become genuinely free for new content --
    # e.g. dragging the consumer's own real output closer, now that
    # _ensure_output_binding no longer pins it near a creator that doesn't
    # render (see that function's _is_locked check). Only step_index moves,
    # never track_id -- same row, just further out where nothing renders
    # (hiddenChainNodeIds) so it's invisible regardless of exact column.
    # Neither move touches _ensure_output_binding (a direct column write, not
    # a PATCH) -- that's fine, both nodes already count as locked the moment
    # collapse_target_id below is set, which is exactly the condition that
    # function itself now waives the position constraint for.
    start_kind = await scope_start_kind(db, track.project_id, track.dashboard_id)
    result = await db.execute(
        select(Node.step_index).where(Node.track_id == asset.track_id, Node.status != NodeStatus.discarded)
    )
    max_step = max((s for (s,) in result.all()), default=-1)
    park_asset_step = max_step + 1
    if _kind_for_step(start_kind, park_asset_step) != NodeKind.asset:
        park_asset_step += 1
    park_target_step = park_asset_step + 1

    asset.step_index = park_asset_step
    target.step_index = park_target_step
    asset.collapse_target_id = target.id
    await db.commit()
    await db.refresh(asset)
    return asset


@router.post("/{node_id}/expand", response_model=NodeRead)
async def expand_node(node_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Reverses collapse_node's parking move -- best-effort: if the user put
    something new in this chain's old S+1/S+2 columns since collapsing (the
    whole point of freeing them), there's nowhere left to restore this asset
    and its consumer to, and this 409s explaining that rather than silently
    colliding with it or picking some other spot the user never asked for."""
    asset = await db.get(Node, node_id)
    if asset is None:
        raise HTTPException(404, "Node not found")
    if asset.collapse_target_id is None:
        raise HTTPException(409, "This asset isn't collapsed")
    creator = await db.get(Node, asset.created_by_node_id)
    target = await db.get(Node, asset.collapse_target_id)
    if creator is None or target is None:
        # Creator or consumer got deleted out from under this collapse --
        # nothing coherent to restore a position relative to; just unlock.
        asset.collapse_target_id = None
        await db.commit()
        await db.refresh(asset)
        return asset

    restore_asset_step = creator.step_index + 1
    restore_target_step = restore_asset_step + 1
    result = await db.execute(
        select(Node).where(
            Node.track_id == asset.track_id,
            Node.step_index.in_([restore_asset_step, restore_target_step]),
            Node.status != NodeStatus.discarded,
            Node.id.notin_([asset.id, target.id]),
        )
    )
    blocker = result.scalars().first()
    if blocker is not None:
        raise HTTPException(
            409,
            "Something else now occupies this chain's original cells -- move or remove it first, then expand again.",
        )

    asset.step_index = restore_asset_step
    target.step_index = restore_target_step
    asset.collapse_target_id = None
    await db.commit()
    await db.refresh(asset)
    return asset


@router.post("/{node_id}/generate", response_model=NodeGenerateRead)
async def generate_node(node_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db)):
    node = await db.get(Node, node_id, with_for_update=True)
    if not node:
        raise HTTPException(404, "Node not found")
    if node.kind != NodeKind.workflow:
        raise HTTPException(400, "Only workflow-kind nodes can be generated -- asset nodes are filled by upload or by their source workflow")
    if (node.node_type or "").startswith("native.tripo_"):
        raise HTTPException(409, "Run the Studio workflow with a confirmed estimate or chat approval")
    await _reject_if_locked(db, node)
    existing = await _find_existing_agent_task(db, node)
    if existing is not None:
        job, chat_status = existing
        task_updated = False
        if job is not None and job.external_job_id and job.status in (
            JobStatusEnum.running, JobStatusEnum.error, JobStatusEnum.done,
        ):
            effective = await resolve_effective_template(db, node)
            track = await db.get(Track, node.track_id)
            project = await db.get(Project, track.project_id)
            slot_metadata = {}
            inputs = await resolve_node_inputs(
                db, node, effective.param_schema, effective.defaults,
                by_reference=True, slot_metadata=slot_metadata,
            )
            try:
                task_updated = await revise_agent_task(job.external_job_id, project.name, inputs)
            except TaskError as exc:
                raise HTTPException(exc.status, str(exc)) from exc
            if task_updated:
                job.input_metadata = node_metadata.merge([job.input_metadata, *slot_metadata.values()]) or None
                await db.flush()
        # Older watchers could mark a quota-paused task as failed. Reattach
        # the same persisted job so it can finish through the normal path.
        if job is not None and job.status in (JobStatusEnum.error, JobStatusEnum.done) and (
            task_updated or (job.status == JobStatusEnum.error and chat_status != "failed")
        ):
            job_id = str(job.id)
            job.status = JobStatusEnum.running
            job.error = None
            job.finished_at = None
            node.status = NodeStatus.running
            node.error = None
            await db.commit()
            await job_queue.enqueue(_resume_orphaned_job, job_id)
            await db.refresh(node)
        elif task_updated:
            await db.commit()
        return NodeGenerateRead.model_validate(node).model_copy(update={
            "reused_agent_task": True,
            "agent_chat_id": job.external_job_id if job else None,
            "agent_chat_status": chat_status,
            "task_updated": task_updated,
        })
    if node.status in (NodeStatus.queued, NodeStatus.running):
        raise HTTPException(409, "Node is already generating")

    # Checked here, before ever touching a backend -- has_room_for_output
    # mirrors the same search/insert-or-raise _get_or_create_output_asset_node
    # runs once a job finishes (worker/tasks.py's _locate_output_row), so a
    # generation that would end up unable to place its output (because doing
    # so would split some OTHER node's own row-span apart) gets rejected
    # up front instead of wasting a real backend generation on it. Skipped
    # only if there's no template to resolve is_native from -- that already
    # fails generation its own way below.
    effective = await resolve_effective_template(db, node)
    if effective is not None and not await has_room_for_output(db, node, effective.settles_output):
        raise HTTPException(
            409,
            "This node's output cell is blocked in a way that can't be resolved automatically -- inserting a row here would "
            "split another node's own row-span apart. Move things around manually first.",
        )

    if google_batch.wants_batch(node):
        await google_batch.create(db, [node])
        await db.refresh(node)
        return node

    node.status = NodeStatus.queued
    await db.commit()
    await power_manager.on_new_node_job(
        str(node.id),
        is_agent=(request.headers.get(AGENT_ACTOR_HEADER) or "").lower() == "agent",
        node_type=node.node_type,
    )
    await job_queue.enqueue(enqueue_node_job, str(node.id))
    await db.refresh(node)
    return node


async def _find_existing_agent_task(db: AsyncSession, node: Node) -> tuple[Job | None, str] | None:
    try:
        return await existing_agent_task(db, node)
    except TaskError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/{node_id}/cancel", response_model=NodeRead)
async def cancel_node(node_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Stop every variant this node still has in flight -- queued, waiting for
    a backend or running. Variants that already finished are kept, and the
    node settles on them (worker/tasks.py's _finalize_node_if_done) once the
    last cancellation lands. Each one goes through the same cancel_job as
    POST /api/jobs/{id}/cancel; this just saves every caller from having to
    work out which of a node's jobs are still live."""
    node = await db.get(Node, node_id)
    if not node:
        raise HTTPException(404, "Node not found")
    if (node.node_type or "").startswith("native.tripo_"):
        from app.core.tripo_jobs import cancel_workflow
        try:
            await cancel_workflow(db, node)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        await db.refresh(node)
        return node
    result = await db.execute(
        select(Job.id).where(
            Job.node_id == node_id,
            Job.status.in_((JobStatusEnum.pending, JobStatusEnum.running, JobStatusEnum.waiting_for_backend)),
        )
    )
    for job_id in result.scalars().all():
        await job_queue.enqueue(cancel_job, str(job_id))
    return node


@router.post("/{node_id}/discard", response_model=NodeRead)
async def discard_node(node_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    node = await db.get(Node, node_id)
    if not node:
        raise HTTPException(404, "Node not found")
    if node.kind == NodeKind.asset and node.collapse_target_id is not None:
        raise HTTPException(409, "This asset is collapsed -- expand it first before discarding.")
    if node.kind == NodeKind.workflow:
        await _reject_if_locked(db, node)
    node.status = NodeStatus.discarded
    await db.commit()
    await db.refresh(node)
    await _broadcast(db, node.track_id, _node_event(node.id, node.status))
    return node


@router.post("/{node_id}/reroll", response_model=NodeRead, status_code=201)
async def reroll_node(node_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db)):
    """Re-roll: none of the N variants were good -> the old step is marked
    discarded (kept for history) and a new step with the same inputs is created
    and immediately queued for a fresh generation."""
    old = await db.get(Node, node_id, with_for_update=True)
    if not old:
        raise HTTPException(404, "Node not found")
    if old.kind != NodeKind.workflow:
        raise HTTPException(400, "Only workflow-kind nodes can be re-rolled -- re-upload to an asset node instead")
    if (old.node_type or "").startswith("native.tripo_"):
        raise HTTPException(409, "Use the Studio workflow Generate button for a fresh result")
    await _reject_if_locked(db, old)
    existing = await _find_existing_agent_task(db, old)
    if existing is not None and existing[1] not in ("done", "failed"):
        job, _ = existing
        chat = f" {job.external_job_id}" if job and job.external_job_id else ""
        raise HTTPException(409, f"Agent task{chat} is still in progress. Use Generate to keep following the existing task.")

    # Discard every output the old node ever produced too (own_output_nodes,
    # not just whatever's positionally at its old cell -- see
    # worker/tasks.py's own_output_nodes/_get_or_create_output_asset_node,
    # a workflow can accumulate more than one over several regenerate
    # cycles), so the re-rolled run gets an entirely fresh start instead of
    # appending its results next to any of them. new_node below gets a
    # brand-new id, so own_output_nodes(new_node.id) is empty regardless --
    # nothing further to do to make that true.
    old_outputs = await own_output_nodes(db, old.id)
    old_output_ids = [out.id for out in old_outputs]
    for old_output in old_outputs:
        old_output.status = NodeStatus.discarded

    # Checked here, before creating anything -- same reasoning and same
    # failure mode as generate_node's own pre-check (see its comment,
    # 2026-07-20 incident): old's own prior outputs were just discarded
    # above, so they don't count against this.
    effective = await resolve_effective_template(db, old)
    if effective is not None and not await has_room_for_output(db, old, effective.settles_output):
        raise HTTPException(
            409,
            "This node's output cell is blocked in a way that can't be resolved automatically -- inserting a row here would "
            "split another node's own row-span apart. Move things around manually first.",
        )

    old.status = NodeStatus.discarded
    # Flush the discard BEFORE inserting new_node at the same (track_id,
    # step_index): the partial unique index uq_nodes_live_cell (migration
    # 0011) only excludes discarded rows, and SQLAlchemy's unit of work can
    # otherwise order this INSERT ahead of the UPDATE within one flush,
    # tripping the constraint on a transient duplicate that resolves a
    # statement later. Flushing here makes old already-discarded in the DB
    # when new_node inserts.
    await db.flush()

    new_node = Node(
        track_id=old.track_id,
        step_index=old.step_index,
        kind=NodeKind.workflow,
        node_type=old.node_type,
        inputs=old.inputs,
        params=old.params,
        requested_variants=old.requested_variants,
        backend_mode=old.backend_mode,
        manual_backend_id=old.manual_backend_id,
        use_api=old.use_api,
        is_agent_created=old.is_agent_created,
        status=NodeStatus.queued,
    )
    db.add(new_node)
    await db.commit()
    await db.refresh(new_node)

    await _broadcast(
        db,
        old.track_id,
        _node_event(old.id, NodeStatus.discarded),
        *(_node_event(out_id, NodeStatus.discarded) for out_id in old_output_ids),
        _node_event(new_node.id, new_node.status),
    )

    if google_batch.wants_batch(new_node):
        await google_batch.create(db, [new_node])
        await db.refresh(new_node)
        return new_node

    await power_manager.on_new_node_job(
        str(new_node.id),
        is_agent=(request.headers.get(AGENT_ACTOR_HEADER) or "").lower() == "agent",
        node_type=new_node.node_type,
    )
    await job_queue.enqueue(enqueue_node_job, str(new_node.id))
    return new_node


@router.post("/{node_id}/duplicate", response_model=NodeRead, status_code=201)
async def duplicate_node(node_id: uuid.UUID, payload: NodeDuplicate, db: AsyncSession = Depends(get_db)):
    """A genuine copy of a workflow node at the grid cell the client names: same
    template plus every local setting (params, slot refs, variants, backend
    mode/manual backend, use_api), sharing nothing with the original afterwards.
    Deliberately NOT the asset world's "+ ref elsewhere" (asset.refasset, a
    pointer to one asset placed in two cells) -- this is a second independent
    node, so editing or generating either one leaves the other alone.

    Nothing about the original's *results* comes along: status starts at draft,
    with no jobs and no outputs, and created_by_node_id / collapse_target_id are
    left NULL -- the copy is nobody's materialized output and isn't part of the
    original's collapsed chain.

    Placement is intent-only, like move_node: the client says which cell the user
    picked and this either accepts it or 409s. Unlike move_node, the target cell
    may be in a different dashboard than the source node's own -- see
    NodeDuplicate.target_dashboard_id."""
    old = await db.get(Node, node_id)
    if not old:
        raise HTTPException(404, "Node not found")
    if old.kind != NodeKind.workflow:
        raise HTTPException(
            400,
            "Only workflow-kind nodes can be duplicated -- an asset goes in a second cell as a reference instead (asset.refasset)",
        )
    home = await db.get(Track, old.track_id)
    if home is None:
        raise HTTPException(409, "Node has no track.")

    # The destination scope is named explicitly, not assumed equal to the
    # source's own (see NodeDuplicate.target_dashboard_id) -- only checking
    # that it's a real dashboard in the same project, since a copy is a fresh
    # node with no creator/output binding to strand.
    target_dashboard_id = payload.target_dashboard_id
    if target_dashboard_id is not None:
        dest_dashboard = await db.get(Dashboard, target_dashboard_id)
        if dest_dashboard is None or dest_dashboard.project_id != home.project_id:
            raise HTTPException(404, "Dashboard not found")

    ordered = await ordered_tracks(db, home.project_id, target_dashboard_id)
    if not (0 <= payload.target_row < len(ordered)) or payload.target_step < 0:
        raise HTTPException(409, "Target cell is off the grid.")

    # Column kind is a per-scope parity pattern, not a per-node choice (see
    # create_node) -- a workflow copy only ever belongs in a workflow column.
    start_kind = await scope_start_kind(db, home.project_id, target_dashboard_id)
    if start_kind is not None and _kind_for_step(start_kind, payload.target_step) != NodeKind.workflow:
        raise HTTPException(409, "That column holds asset cells -- a workflow copy needs a workflow column.")

    target_track = ordered[payload.target_row]
    await _ensure_slot_free(db, target_track.id, payload.target_step)

    # Shared with the whole-grid copy (core/subgraph_copy.py), so "every local
    # setting, none of the results" means one thing in both.
    new_node = workflow_node_copy(old, track_id=target_track.id, step_index=payload.target_step)
    db.add(new_node)
    await db.flush()
    # Same as create_node: a workflow that already carries a template needs its
    # input-slot rows materialized right below wherever it just landed.
    if new_node.node_type:
        await ensure_span_rows(db, new_node)
    await db.commit()
    await db.refresh(new_node)
    return new_node


ticket_router = APIRouter(prefix="/api", tags=["upload-ticket"])


@ticket_router.post("/upload-ticket/{ticket}", response_model=AssetRead, status_code=201)
async def upload_with_ticket(ticket: str, file: UploadFile, db: AsyncSession = Depends(get_db)):
    """Public (the ticket is the credential, see core/upload_tickets.py): same
    effect as POST /api/nodes/{id}/upload-asset on the ticket's node. A failed
    upload doesn't spend a use."""
    from app.core import upload_tickets

    t = upload_tickets.peek(ticket)
    if t is None:
        raise HTTPException(403, "Upload ticket is invalid, expired or used up -- ask for a new one")
    node_id = t.node_id
    row = None
    if node_id is None:
        from app.api.routes.bridge import _drop_row, _new_row_cell

        row = await _new_row_cell(t.project_id, t.dashboard_id, db)
        node_id = uuid.UUID(row["node_id"])
    try:
        result = await upload_asset_to_node(node_id, file, kind=None, unnamed=False, db=db)
    except Exception:
        if row:
            await _drop_row(row["track_id"])
        raise
    t.uses_left -= 1
    return result


@ticket_router.post("/upload-tickets")
async def create_upload_ticket(payload: dict, db: AsyncSession = Depends(get_db)):
    """Authenticated: mint a ticket (MCP `create_upload_ticket`) for one asset
    node, or -- with project_id -- for a whole graph (one new row per file)."""
    import time
    from app.core import upload_tickets

    def _uuid(name: str, required: bool = True):
        v = payload.get(name)
        if not v:
            if required:
                raise HTTPException(422, f"{name} is required")
            return None
        try:
            return uuid.UUID(str(v))
        except ValueError:
            raise HTTPException(422, f"{name} must be a UUID")

    node_id = _uuid("node_id", required=False)
    project_id = dashboard_id = None
    if node_id:
        node = await db.get(Node, node_id)
        if not node:
            raise HTTPException(404, "Node not found")
        if node.kind != NodeKind.asset or node.node_type == SUBGRAPH_NODE_TYPE:
            raise HTTPException(400, "Only plain asset cells accept uploads")
    else:
        project_id = _uuid("project_id")
        dashboard_id = _uuid("dashboard_id", required=False)
        dash = await db.get(Dashboard, dashboard_id) if dashboard_id else None
        if dashboard_id and (dash is None or dash.project_id != project_id):
            raise HTTPException(404, "That dashboard is not in this project")
        if not dashboard_id and not await db.get(Project, project_id):
            raise HTTPException(404, "Project not found")
    key, t = upload_tickets.create(node_id, int(payload.get("max_files", 20)), int(payload.get("minutes", 30)),
                                   project_id, dashboard_id)
    return {"path": f"/api/upload-ticket/{key}", "max_files": t.uses_left,
            "expires_in_minutes": max(1, round((t.expires - time.time()) / 60))}
