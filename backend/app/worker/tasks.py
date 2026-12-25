import asyncio
import base64
import logging
import random
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import delete, select, update

from app.core import node_metadata, node_watch
from app.config import get_settings
from app.core import dispatch_stats, dispatcher, google_batch, google_budget, push
from app.core.asset_types import (
    SelectAssetNode,
    SingleAssetNode,
    explicit_ref_asset,
    is_picker_type,
    resolve_asset_node,
)
from app.core.comfyui_backend import ComfyUIBackend, wait_with_timeout
from app.core.job_backend import AssetInput
from app.core.job_backend import JobStatus as BackendJobStatus
from app.core.node_types import reserved_slot_target, resolve_effective_template, slot_fields
from app.core.queue import job_queue
from app.core.storage import get_storage
from app.core.idea_macros import apply_macros, project_idea_texts
from app.core.template_engine import PRUNE_FIELD, validate_params
from app.core.track_order import ordered_tracks, scope_of, splice_after
from app.core.ws_manager import ws_manager
from app.db.base import async_session_maker
from app.db.models import (
    ApiUsageLog,
    Asset,
    Backend,
    ExecutionType,
    Job,
    JobStatusEnum,
    Node,
    NodeKind,
    NodeStatus,
    Project,
    Track,
)

logger = logging.getLogger(__name__)

# job id -> the asyncio.Task actually running that job's submit/wait/result
# cycle inside run_variant_job. cancel_job() cancels this directly instead of
# only marking the DB row and hoping the backend's own /interrupt call (which
# a wedged or merely slow-to-react backend can simply not honor) eventually
# makes status() polling notice. Without this, a cancelled-but-still-running
# job kept occupying one of job_queue's worker_concurrency slots until the
# backend finished on its own -- and with several such zombies (e.g. every
# job cancelled while still queued-but-not-started on a slow backend, which
# status() can't ever distinguish from "not picked up yet", see its
# docstring) the whole queue stopped dispatching anything at all (2026-09-14
# incident). Populated right before the network/poll work starts, popped in
# the same `finally` that already releases the dispatch_stats sample.
_running_job_tasks: dict[str, asyncio.Task] = {}

# ComfyUI seed widgets -- including custom ones like ComfyUI-Easy-Use's "easy
# seed" node -- reject values above 2**50 (1125899906842624): seen in
# practice as "Value ... bigger than max of 1125899906842624: seed" prompt
# validation errors from ComfyUI itself, which silently drops the whole
# output rather than clamping. random.randint(0, 2**63 - 1) routinely
# exceeded that, so stay under the tightest known limit rather than the
# full int64 range.
MAX_SEED_VALUE = 2**50 - 1
# Node.params key holding a person-chosen seed; absent/None = random per run.
FIXED_SEED_KEY = "fixed_seed"


async def selected_or_latest_output(db, node: Node) -> Asset | None:
    """A node's settled asset -- its *face*, in core/asset_types.py's terms.

    Position-based lookup (cell_index) can land on any asset cell, including
    the two pointer kinds that own no Asset
    row of their own, so none of them may query Asset.node_id directly: a
    refasset would come up empty and silently drop the slot (2026-07-18
    incident: native.character_chart's compose KeyError'd on a missing head_1
    because that cell held a refasset), and a subgraph pointer the same, for
    its own reason. Which pointer to follow is each kind's own business --
    that lives in AssetNodeBackend.face, not here."""
    backend = resolve_asset_node(node)
    if backend is None:
        return None
    return await backend.face(db, node)


async def _asset_at_cell_index(db, node: Node, index: int) -> Asset | None:
    """Position-based input resolution for the row-span paradigm (mirrors
    the frontend's Grid.tsx effectiveRow/nodesByRowStep): slot `index` reads
    whatever asset node sits `index` tracks below this workflow node's own
    home track in the project's list order (core/track_order.py), in the
    column right before it. A node's row is always exactly its track's
    position -- "moving" a node to a different row means reassigning its
    track_id (see Grid.tsx's dropAssetAt/applyRowMove), never a display-only
    override. Deliberately independent of the frontend's span-sizing/collision
    calculation -- this only cares what's actually sitting in that one grid
    cell right now, not how big the workflow node's card is currently
    rendered as."""
    home_track = await db.get(Track, node.track_id)
    if home_track is None:
        return None
    ordered = await ordered_tracks(db, *scope_of(home_track))
    pos = {t.id: i for i, t in enumerate(ordered)}
    home_pos = pos.get(home_track.id)
    if home_pos is None or home_pos + index >= len(ordered):
        return None
    target_track = ordered[home_pos + index]
    target_step = node.step_index - 1
    result = await db.execute(
        select(Node).where(
            Node.track_id == target_track.id,
            Node.kind == NodeKind.asset,
            Node.step_index == target_step,
            Node.status != NodeStatus.discarded,
        )
    )
    asset_node = result.scalars().first()
    if asset_node is None:
        return None
    return await selected_or_latest_output(db, asset_node)


async def own_output_nodes(db, workflow_node_id) -> list[Node]:
    """Every non-discarded asset node a workflow has ever produced --
    Node.created_by_node_id is the authoritative link (see db/models.py's
    docstring), set once below and never touched afterward, so this finds
    them regardless of where drag/drop has since moved any of them (see
    api/routes/nodes.py's _ensure_output_binding for the rule constraining
    where that even is). Oldest first -- callers wanting "the newest" (the
    one this generation run is/was actually working on -- see
    _finalize_node_if_done) take [-1]; reroll_node wants all of them, to
    discard the lot alongside the workflow node they came from."""
    result = await db.execute(
        select(Node).where(Node.created_by_node_id == workflow_node_id, Node.status != NodeStatus.discarded).order_by(Node.created_at)
    )
    return list(result.scalars().all())


async def _actual_row_span(db, node: Node, desired: int, ordered: list[Track], pos: dict) -> int:
    """Mirrors Grid.tsx's rowSpanByNode exactly: a workflow node's real
    row-span stops growing the moment its OWN column hits another node
    below it -- it can never claim more of the adjacent asset column's rows
    as its own slots than that, regardless of how many its template asks
    for (desired). Needed by _splice_after_would_split_a_span to know how far
    down each OTHER workflow node's dependents actually reach. `ordered`/`pos`
    are the project's list order (core/track_order.py) passed in so the whole
    split check reuses one snapshot."""
    if desired <= 1:
        return 1
    start = pos.get(node.track_id)
    if start is None:
        return 1
    span = 1
    while span < desired and start + span < len(ordered):
        candidate = ordered[start + span]
        blocked = await db.execute(
            select(Node).where(
                Node.track_id == candidate.id, Node.step_index == node.step_index, Node.status != NodeStatus.discarded
            )
        )
        if blocked.scalars().first() is not None:
            break
        span += 1
    return span


async def _splice_after_would_split_a_span(db, project_id, after_pos: int, ordered: list[Track], pos: dict, exclude_node_id=None) -> bool:
    """True if splicing a fresh track right after list position `after_pos`
    (shifting every track after it down by one, as _locate_output_row's
    insert branch does) would split some OTHER workflow node's row-span apart
    from its own row -- a node whose own position is <= after_pos but whose
    actual span (_actual_row_span) reaches strictly past after_pos. Its own
    row wouldn't shift while some of its cell_index-addressed dependent rows
    would, breaking positional input resolution for whatever was in between
    (2026-07-20 incident: the first "insert instead of failing" fix didn't
    check this and could silently corrupt an unrelated node's inputs instead
    of just refusing the doomed generation).

    exclude_node_id skips one workflow -- used when the splice is deliberately
    growing THAT node's own span (ensure_span_rows / recompute_span), where
    "splitting" it is the whole point, not a hazard.

    "Span" here means reserved_slot_target (core/node_types.py), i.e. each
    OTHER node's own current reservation -- not its template's declared max --
    since 2026-09-26 a node past its own visible_slot_count no longer keeps
    those rows reserved at all (see grid_layout.py's compute_layout)."""
    # Scoped to the tracks the caller already resolved (`pos` is exactly one
    # dashboard's track set) rather than to the whole project: positions only
    # mean anything within a single grid scope, and a workflow sitting in some
    # other dashboard has no bearing on a splice here. Filtering on the project
    # instead would drag those in and rely on `pos.get()` below returning None
    # to skip them -- true today, but only by accident.
    result = await db.execute(
        select(Node).where(
            Node.track_id.in_(list(pos.keys())),
            Node.kind == NodeKind.workflow,
            Node.status != NodeStatus.discarded,
        )
    )
    for node in result.scalars().all():
        if exclude_node_id is not None and node.id == exclude_node_id:
            continue
        node_pos = pos.get(node.track_id)
        if node_pos is None or node_pos > after_pos:
            continue
        effective = await resolve_effective_template(db, node)
        if effective is None:
            continue
        # reserved_slot_target (core/node_types.py), not the template's full
        # declared max: as of 2026-09-26 a node's real reservation stops at
        # its own visible_slot_count (see grid_layout.py's compute_layout),
        # so a row beyond that is legitimately available to whatever else is
        # there -- using the full max here would still treat it as part of
        # this node's span and wrongly refuse splices past it.
        desired = reserved_slot_target(node, effective.param_schema)
        span = await _actual_row_span(db, node, max(desired, 1), ordered, pos)
        if node_pos + span > after_pos + 1:
            return True
    return False


async def _locate_output_row(db, workflow_node: Node, *, materialize: bool) -> Track | None:
    """Walks down from workflow_node's own row looking for a Track whose
    output cell (workflow_node.step_index + 1) is empty. Growing into the
    next row down needs that row's cell in the WORKFLOW's OWN column to be
    empty too; if it's genuinely occupied by something else, this INSERTS a
    fresh blank Track right there instead of giving up -- the same
    operation Grid.tsx's insertTracksAt does for a manual "insert row"
    (shift every Track at or after that row_index down by one, then create
    a new one in the gap), just triggered here instead of by a user click.

    Only when that's actually safe, though: if some OTHER workflow node's
    own row-span would be split apart by the shift (_splice_after_would_split_a_span),
    this still raises RuntimeError instead of silently corrupting it --
    growing into open space is fine, but not at the cost of breaking
    something unrelated.

    materialize controls side effects: True (the real claim,
    _claim_new_output_cell) actually creates/splices Tracks and returns one
    to use. False (a pure read-only probe, has_room_for_output) returns
    None instead wherever the True path would have to materialize
    something -- the caller only needs to know whether a claim would
    succeed (or raise) right now, not actually make one.

    "Insert a row" is now a linked-list splice (core/track_order.py) rather
    than a dense-row_index shift, so there's no bulk renumber to get wrong --
    but the positional split hazard is unchanged (splicing after position P
    still shifts every later track's derived row number by one), so the
    _splice_after_would_split_a_span guard stays.

    2026-07-20 incident/fix history: this used to always raise on a blocked
    row, discovered only after a ComfyUI render had already finished and
    there was nowhere to put it -- a real generation thrown away. Making
    growth insert a row removed that failure mode for the common case, but
    the very next iteration of that same fix had to bring the raise back for
    the specific case where insertion itself would be unsafe -- "never fails"
    and "never corrupts something else" turned out to be in tension, and the
    second one wins."""
    home = await db.get(Track, workflow_node.track_id)
    output_step = workflow_node.step_index + 1
    project_id = home.project_id
    # Output rows belong to the workflow's own dashboard, not the main grid.
    dashboard_id = home.dashboard_id

    ordered = await ordered_tracks(db, project_id, dashboard_id)
    pos = {t.id: i for i, t in enumerate(ordered)}
    i = pos.get(home.id)
    if i is None:
        return None

    while True:
        row = ordered[i]
        existing = await db.execute(
            select(Node).where(Node.track_id == row.id, Node.step_index == output_step, Node.status != NodeStatus.discarded)
        )
        if existing.scalars().first() is None:
            return row

        # Need to grow one track further down in the workflow's OWN column.
        if i + 1 >= len(ordered):
            # True bottom of the list -- appending a fresh track at the tail
            # shifts nothing else, so it's always safe. Its output cell is
            # empty by construction, so it's the row to use.
            if not materialize:
                return None
            new_row = Track(project_id=project_id, dashboard_id=dashboard_id)
            db.add(new_row)
            await db.flush()
            await splice_after(db, project_id, new_row, ordered[-1], dashboard_id=dashboard_id)
            await db.flush()
            return new_row

        next_row = ordered[i + 1]
        occupied = await db.execute(
            select(Node).where(
                Node.track_id == next_row.id, Node.step_index == workflow_node.step_index, Node.status != NodeStatus.discarded
            )
        )
        if occupied.scalars().first() is None:
            i += 1
            continue

        # Blocked: next_row's own column already belongs to something else.
        # Splice a fresh track right after `row` (position i) -- but only if
        # nothing ELSE's row-span would be torn apart by the resulting
        # positional shift (see _splice_after_would_split_a_span).
        if await _splice_after_would_split_a_span(db, project_id, i, ordered, pos):
            raise RuntimeError(
                "No room to grow this workflow's output -- inserting a row here would split another node's own row-span apart."
            )
        if not materialize:
            return None
        new_row = Track(project_id=project_id, dashboard_id=dashboard_id)
        db.add(new_row)
        await db.flush()
        await splice_after(db, project_id, new_row, row, dashboard_id=dashboard_id)
        await db.flush()
        return new_row


async def _claim_new_output_cell(db, workflow_node: Node, is_native: bool) -> Node:
    """Finds an empty cell in workflow_node's own output column (inserting
    a row to make one if needed -- see _locate_output_row) and creates a
    fresh output node there, bound via created_by_node_id -- used both for
    a workflow's first-ever result and, for a ComfyUI node with no live
    picker left among its existing outputs, a fresh batch of variants that
    doesn't disturb anything already settled."""
    row = await _locate_output_row(db, workflow_node, materialize=True)
    # A native node is deterministic and yields exactly one result, so it settles
    # straight away; a ComfyUI batch lands as still-undecided candidates. node_type
    # is the only thing recording that -- "is this a picker" is read back through
    # is_picker_type(node_type), never a second stored flag.
    asset_node = Node(
        track_id=row.id,
        step_index=workflow_node.step_index + 1,
        kind=NodeKind.asset,
        status=NodeStatus.running,
        node_type=SingleAssetNode.node_type if is_native else SelectAssetNode.node_type,
        created_by_node_id=workflow_node.id,
        is_agent_created=workflow_node.is_agent_created,
    )
    db.add(asset_node)
    await db.flush()
    return asset_node


async def has_room_for_output(db, workflow_node: Node, is_native: bool) -> bool:
    """Pre-flight, read-only check for routes/nodes.py's generate/reroll
    endpoints -- True iff _get_or_create_output_asset_node would either
    reuse an existing output (no room needed at all) or successfully claim
    one (inserting a row if needed) for this workflow's next result, run
    right now before ever dispatching to a backend. False only for the
    still-real failure mode: claiming would have to split another node's
    own row-span apart (_splice_after_would_split_a_span) to do it. Mirrors
    _get_or_create_output_asset_node's own branching (keep the two in
    sync): a native target or a live ComfyUI picker means an existing node
    gets reused, not claimed, so no search is even needed in those cases."""
    existing = await own_output_nodes(db, workflow_node.id)
    if existing:
        if is_native:
            return True
        if any(is_picker_type(n.node_type) for n in existing):
            return True

    try:
        await _locate_output_row(db, workflow_node, materialize=False)
        return True
    except RuntimeError:
        return False


async def _clear_asset_node_outputs(db, asset_node: Node) -> None:
    """Deletes every existing Asset under asset_node, in storage and in the
    DB -- used only by _get_or_create_output_asset_node's native-overwrite
    path (a deterministic node's regenerate replaces its one result rather
    than accumulating pixel-identical reruns)."""
    result = await db.execute(select(Asset).where(Asset.node_id == asset_node.id))
    assets = list(result.scalars().all())
    storage = get_storage()
    for asset in assets:
        storage.delete_object(asset.storage_key)
        await db.delete(asset)
    await db.flush()


async def _get_or_create_output_asset_node(db, workflow_node: Node, is_native: bool) -> Node:
    """A workflow node's results never attach to itself -- they materialize as
    an asset-kind node bound to it via created_by_node_id (Node.created_by_node_id,
    set here and nowhere else -- see db/models.py's docstring), created lazily
    on first result and reused by every variant job of the same generation run.

    - No existing output at all -- claims a fresh cell (_claim_new_output_cell).
    - Native (is_native, see core/node_types.py): deterministic, always runs
      exactly one variant (enqueue_node_job forces requested_variants to 1
      for them server-side) -- a regenerate replaces the existing output's
      content wholesale rather than accumulating pixel-identical reruns
      ("maybe I fixed a bug and I'm regenerating" is the normal case here,
      not an edge case).
    - ComfyUI workflow node with a still-undecided picker (asset.select)
      among its own outputs: new variants join it, old candidates untouched
      -- the normal multi-variant-per-click case, and also what every
      variant job after the first one in the same click converges back to.
    - ComfyUI workflow node whose own outputs are all already settled
      (asset.single): nothing left undecided to add to, so this is a fresh
      batch -- claims its own fresh cell instead, leaving prior results
      alone."""
    existing = await own_output_nodes(db, workflow_node.id)

    if not existing:
        return await _claim_new_output_cell(db, workflow_node, is_native)

    if is_native:
        target = existing[-1]
        await _clear_asset_node_outputs(db, target)
        target.status = NodeStatus.running
        target.error = None
        return target

    picker = next((n for n in existing if is_picker_type(n.node_type)), None)
    if picker is not None:
        return picker

    return await _claim_new_output_cell(db, workflow_node, is_native)


async def resolve_node_inputs(
    db,
    node: Node,
    param_schema: dict[str, Any] | None,
    defaults: dict[str, Any] | None = None,
    by_reference: bool = False,
    variant_index: int = 0,
    slot_metadata: dict | None = None,
    glb_slots: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Merge Node.inputs (InputRef list, matched positionally to image/file
    slot fields in param_schema) with Node.params (direct values for the
    rest) into the flat dict a JobBackend.submit() expects.

    This runs once per variant job (see run_variant_job), so a field marked
    "seed" in param_schema gets a fresh random value on every call regardless
    of whatever's stored in Node.params -- requesting N variants means N
    different seeds instead of N identical (and thus ComfyUI-cached, see
    _wait_for_completion) runs of the same generation. The field is hidden
    from NodeCell's param form (frontend/src/components/NodeCell.tsx) since
    there's nothing meaningful for the user to set on it.

    param_schema/defaults come from resolve_effective_template's
    EffectiveTemplate -- works the same whether it's native (code registry)
    or template (DB) backed.

    by_reference: a slot's asset comes back as an AssetInput (id, kind, mime)
    instead of its bytes -- for a backend that passes it on by id."""
    fields = (param_schema or {}).get("fields", [])
    slot_field_names = [f["name"] for f in slot_fields(param_schema)]
    optional_slot_names = {f["name"] for f in slot_fields(param_schema) if not f.get("required", True)}
    fixed_image_field_names = [
        f["name"] for f in fields if f.get("type") in ("image", "file", "video", "audio") and f.get("fixed")
    ]
    seed_fields = [f["name"] for f in fields if f.get("type") == "seed"]
    storage = get_storage()

    resolved: dict[str, Any] = dict(node.params or {})
    # A node's own "fixed_seed" (set from the node's settings, or copied from
    # an asset's recorded seed) pins the generation: variant i gets
    # fixed_seed + i so several variants still differ from each other while a
    # re-run reproduces them exactly. Without it every call is random. Kept
    # under its own key, never in the seed field itself -- a template can seed
    # Node.params with a stale default for that field, which must not lock.
    fixed_seed = resolved.pop(FIXED_SEED_KEY, None)
    for field_name in seed_fields:
        if isinstance(fixed_seed, int) and not isinstance(fixed_seed, bool):
            resolved[field_name] = (fixed_seed + variant_index) % (MAX_SEED_VALUE + 1)
        else:
            resolved[field_name] = random.randint(0, MAX_SEED_VALUE)

    # A "fixed" image field's value never comes from a grid cell (see
    # core/node_types.is_slot_field) -- it's a constant baked onto the node
    # type itself at wizard time, base64-encoded in NodeTemplate.defaults, so
    # every instance and every run decodes the same bytes. Still goes through
    # JobBackend.submit()'s normal bytes-upload path (ComfyUIBackend._upload_image)
    # exactly like a slot's resolved asset would -- the only difference is
    # where the bytes come from.
    for field_name in fixed_image_field_names:
        raw = (defaults or {}).get(field_name)
        if isinstance(raw, str) and raw:
            resolved[field_name] = base64.b64decode(raw)

    track = await db.get(Track, node.track_id)

    # `{tag}` macros pointing at idea-board stickers are expanded here, at run
    # time, in this node instance's own params -- never in the capability's
    # baked workflow_json, which is global and would leak one project's
    # character description into every other project sharing that capability
    # (roadmap.md §1, bridge 2). Text-typed fields only: nothing else can
    # meaningfully contain prose.
    text_fields = [f["name"] for f in fields if f.get("type") == "text"]
    macro_fields = [f for f in text_fields if isinstance(resolved.get(f), str) and "{" in resolved[f]]
    if macro_fields:
        idea_texts = await project_idea_texts(db, track.project_id)
        for field_name in macro_fields:
            expanded, unresolved = apply_macros(resolved[field_name], idea_texts)
            resolved[field_name] = expanded
            if unresolved:
                logger.warning(
                    "node %s field '%s': no idea sticker tagged %s -- left as written",
                    node.id,
                    field_name,
                    ", ".join(f"{{{t}}}" for t in unresolved),
                )

    for i, field_name in enumerate(slot_field_names):
        # A slot with no Node.inputs entry yet (the schema grew a new slot --
        # e.g. an existing template got a dedicated mask field, see the
        # "get mask as its own asset" design thread -- after this node's own
        # `inputs` was already saved with fewer entries) isn't "no
        # connection": templateUtils.ts's defaultInputsForSchema documents
        # the row-span paradigm's own invariant as "a fresh slot defaults to
        # reading its own row offset -- position is the connection now,
        # there's nothing left to ask", and NodeCell.tsx's slot-row UI
        # already *displays* that same default (`ref?.index ?? slotIndex`)
        # before the user ever touches it. Generation used to disagree --
        # `continue`d past it entirely, silently leaving whatever literal
        # was baked into workflow_json -- so a node could show "Mask: cell 2"
        # on screen and still submit a placeholder image, with nothing
        # differentiating "genuinely saved" from "just the display default"
        # (2026-08-13 incident, a real prompt validation failure on a
        # dedicated mask slot added after the node itself already existed).
        ref = node.inputs[i] if i < len(node.inputs or []) else {"type": "cell_index", "index": i}
        ref_type = ref.get("type")

        if ref_type == "cell_index":
            idx = ref.get("index")
            asset = await _asset_at_cell_index(db, node, idx) if idx is not None else None
        elif ref_type == "explicit":
            asset = await explicit_ref_asset(db, ref)
        else:
            # Loud rather than silent: an unresolvable slot means the node
            # generates from the wrong image (or none), and the run still
            # "succeeds" -- exactly the failure mode the refasset/subgraph
            # incidents took months to notice. Four legacy ref types
            # (self_prev, track_below_prev, upload, text) were removed here
            # once nothing produced them and no row in the DB used them;
            # this is what would surface one if a stale row ever turned up.
            logger.warning("node %s slot '%s': unknown input ref type %r -- no image resolved", node.id, field_name, ref_type)
            asset = None

        if asset is not None and slot_metadata is not None and (asset.meta or {}).get(node_metadata.KEY):
            slot_metadata[field_name] = asset.meta[node_metadata.KEY]
        if asset is not None and field_name in glb_slots:
            from app.core.mesh_view import projection_mesh_bytes
            resolved[field_name] = await projection_mesh_bytes(asset)
        elif asset is not None and by_reference:
            resolved[field_name] = AssetInput(asset_id=str(asset.id), kind=str(getattr(asset.kind, "value", asset.kind)), mime_type=asset.mime_type)
        elif asset is not None:
            resolved[field_name] = await asyncio.to_thread(storage.get_object, asset.storage_key)
        elif field_name in optional_slot_names:
            # Deliberately empty, not just unconnected -- tell build_workflow
            # to prune this slot's node out of the graph rather than send
            # whatever placeholder was baked in at wizard time (see
            # PRUNE_FIELD's own docstring).
            resolved[field_name] = PRUNE_FIELD

    return resolved


async def enqueue_node_job(node_id: str) -> None:
    async with async_session_maker() as db:
        node = await db.get(Node, node_id)
        if node is None:
            logger.warning("enqueue_node_job: node %s not found", node_id)
            return
        if node.kind != NodeKind.workflow:
            logger.warning("enqueue_node_job: node %s is not a workflow node", node_id)
            return
        effective = await resolve_effective_template(db, node)
        if effective:
            validate_params(effective.param_schema, node.params or {})

        settings = get_settings()
        variants = min(node.requested_variants, settings.max_variants_per_node)
        # Deterministic execution (native, or a comfyui_workflow template
        # whose graph exposes no seed field at all -- see
        # EffectiveTemplate.is_deterministic) -- N variants would just be N
        # pixel-identical outputs at N times the cost, so it's forced to 1
        # regardless of what the node/UI requested.
        if effective and effective.is_deterministic:
            variants = 1

        # Clicking "Generate" again on a node that already ran (allowed once
        # it's done/error -- see nodes.py's generate_node) previously left the
        # old Job rows in place: list_node_jobs returns *all* of a node's jobs
        # ever, with no batch/generation grouping to filter by, so NodeCell.tsx
        # kept rendering one progress bar per historical job, accumulating
        # forever across repeated runs. A fresh generate has nothing to say
        # about those, so clear them first.
        await db.execute(delete(Job).where(Job.node_id == node.id))

        node.status = NodeStatus.queued
        node.error = None
        jobs = []
        for i in range(variants):
            job = Job(node_id=node.id, variant_index=i, status=JobStatusEnum.pending)
            db.add(job)
            jobs.append(job)
        await db.commit()
        for job in jobs:
            await db.refresh(job)

        for job in jobs:
            await job_queue.enqueue(run_variant_job, str(job.id))


async def _poll_until_terminal(instance, external_job_id: str) -> BackendJobStatus:
    """listen_progress() (the WS path) can return without ever having seen the
    backend's completion event -- e.g. the socket closes early -- in which case
    this HTTP-polling fallback is what actually has to notice the job finished.
    Wrapping *this whole loop* (not each individual status() call) in the
    caller's wait_with_timeout is what bounds it: previously each status() call
    got its own fresh timeout budget, so a backend that kept answering "pending"
    forever (e.g. the prompt already dropped out of both /history and /queue)
    made this loop run indefinitely instead of ever timing out."""
    status = await instance.status(external_job_id)
    while status not in (BackendJobStatus.done, BackendJobStatus.error, BackendJobStatus.cancelled):
        await asyncio.sleep(2)
        status = await instance.status(external_job_id)
    return status


async def _wait_for_completion(instance: ComfyUIBackend, external_job_id: str, on_progress) -> BackendJobStatus:
    """Race the WS progress listener against HTTP status polling; act on
    whichever notices completion first.

    Needed because ComfyUI doesn't queue/replay events for a client that
    wasn't connected yet: our WS only opens *after* submit() returns, so a
    fast or cache-hit execution (e.g. an unchanged seed -- see
    resolve_node_inputs) can finish and emit its final "executing" event
    before that connection is even open. listen_progress() then has nothing
    left to receive and would otherwise sit there until job_timeout_seconds,
    even though the result has been sitting in /history the whole time."""
    listen_task = asyncio.create_task(instance.listen_progress(external_job_id, on_progress))
    poll_task = asyncio.create_task(_poll_until_terminal(instance, external_job_id))
    try:
        done, pending = await asyncio.wait({listen_task, poll_task}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        listen_task.cancel()
        poll_task.cancel()
        await asyncio.gather(listen_task, poll_task, return_exceptions=True)
        raise

    if poll_task in done:
        if listen_task in pending:
            listen_task.cancel()
        # Either way, retrieve listen_task's outcome so a WS error that lost
        # the race isn't left as an "exception was never retrieved" warning.
        await asyncio.gather(listen_task, return_exceptions=True)
        return poll_task.result()

    exc = listen_task.exception()
    if exc is None:
        # listen_progress caught the terminal WS event but doesn't itself carry a
        # status -- one direct check now that we know execution is over.
        poll_task.cancel()
        await asyncio.gather(poll_task, return_exceptions=True)
        return await instance.status(external_job_id)

    # The websocket itself dropped (network blip, keepalive ping timeout,
    # etc -- the 2026-08-17 asusi9 log: ConnectionClosedError mid-job) rather
    # than the job failing. That must not fail the job outright: poll_task's
    # HTTP polling is still running right alongside it and is already
    # resilient to transient blips (status() swallows httpx.TransportError,
    # see the 2026-08-14 fix), so fall back to it alone instead of treating a
    # dead websocket as a dead job -- otherwise a generation that finishes
    # fine on the backend never gets its result fetched, because this task
    # raised before poll_task got a chance to notice completion itself.
    logger.warning("progress websocket for %s dropped, falling back to HTTP polling", external_job_id, exc_info=exc)
    return await poll_task


_STALL_POLL_INTERVAL_SECONDS = 60
# Consecutive watchdog checks that find a prompt neither queued nor in history
# before it's treated as lost. Queued prompts are visible to /queue the moment
# /prompt accepts them, so a single miss could only be a racing finish -- which
# finished_status() already covers -- but waiting a few checks keeps one
# flaky snapshot from costing a retry.
_LOST_CHECKS_BEFORE_GIVING_UP = 3
_UNREACHABLE_GRACE_SECONDS = 10
_UNREACHABLE_RETRY_INTERVAL_SECONDS = 2


async def _queue_position_with_grace(instance: ComfyUIBackend, external_job_id: str) -> int | None:
    """A lone dropped/slow response (the 2026-08-14 asusi9 blip) self-heals
    almost immediately and shouldn't cost a job a retry just to notice -- but
    a backend that's genuinely gone shouldn't get to hang the watchdog either.
    Retries queue_position for up to
    _UNREACHABLE_GRACE_SECONDS before giving up and re-raising, so the caller
    can tell "one flaky request" (recovers well within the grace window)
    apart from "backend is actually down" (still failing after it)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _UNREACHABLE_GRACE_SECONDS
    while True:
        try:
            return await instance.queue_position(external_job_id)
        except httpx.TransportError:
            if loop.time() >= deadline:
                raise
            await asyncio.sleep(_UNREACHABLE_RETRY_INTERVAL_SECONDS)


async def _wait_with_stall_detection(instance: ComfyUIBackend, external_job_id: str, on_progress) -> BackendJobStatus:
    """Waits for a ComfyUI generation for however long it actually takes, and
    gives up on it only for a real reason -- never because the progress feed
    has been quiet for a while. A 3D generation can run ~45 minutes with no
    WebSocket progress at all (its work happens in a subprocess that reports
    to ComfyUI's console, not to the progress feed), so silence alone says
    nothing about whether the job is alive.

    Every _STALL_POLL_INTERVAL_SECONDS the watchdog asks ComfyUI itself:
    - still queued or executing -> keep waiting, nothing to do;
    - finished (in /history) while our listener missed the event -> return that
      terminal status, so the caller fetches the result instead of waiting
      on a completion that already happened;
    - neither queued nor in history for _LOST_CHECKS_BEFORE_GIVING_UP checks
      in a row -> the prompt is really gone, raise so the job is retried;
    - backend unreachable for _UNREACHABLE_GRACE_SECONDS -> raise, considered down.
    """
    completion_task = asyncio.create_task(_wait_for_completion(instance, external_job_id, on_progress))
    loop = asyncio.get_running_loop()
    lost_checks = 0

    try:
        while True:
            done, _ = await asyncio.wait({completion_task}, timeout=_STALL_POLL_INTERVAL_SECONDS)
            if completion_task in done:
                return completion_task.result()

            try:
                position = await _queue_position_with_grace(instance, external_job_id)
            except httpx.TransportError as exc:
                completion_task.cancel()
                await asyncio.gather(completion_task, return_exceptions=True)
                raise TimeoutError(
                    f"backend unreachable for {_UNREACHABLE_GRACE_SECONDS}s -- considered down"
                ) from exc

            if position is not None:
                lost_checks = 0
                continue

            terminal = await instance.finished_status(external_job_id)
            if terminal is not None:
                completion_task.cancel()
                await asyncio.gather(completion_task, return_exceptions=True)
                return terminal

            lost_checks += 1
            if lost_checks >= _LOST_CHECKS_BEFORE_GIVING_UP:
                completion_task.cancel()
                await asyncio.gather(completion_task, return_exceptions=True)
                raise TimeoutError(
                    f"prompt neither queued nor in history for {lost_checks} checks -- lost on backend"
                )
    except asyncio.CancelledError:
        completion_task.cancel()
        await asyncio.gather(completion_task, return_exceptions=True)
        raise


async def _materialize_job_result(
    db,
    job: Job,
    node: Node,
    effective,
    instance,
    external_job_id: str,
    project_id: str,
    seed: int | None = None,
    assets: list | None = None,
) -> None:
    """Fetches a finished job's output assets and marks it done -- shared by
    the normal dispatch path (run_variant_job), orphan recovery
    (_resume_orphaned_job), and late agent_task recovery
    (materialize_late_agent_result) so all three attach results identically."""
    settings = get_settings()
    if assets is None:
        assets = await wait_with_timeout(instance.result(external_job_id), settings.job_timeout_seconds)
    storage = get_storage()
    asset_node = await _get_or_create_output_asset_node(db, node, effective.settles_output)
    if effective.settles_output:
        # Its outputs were just replaced wholesale, so the count alone says what
        # the cell is. An agent task may hand in several files, and a cell left
        # as asset.single with two of them draws nothing at all.
        asset_node.node_type = (SelectAssetNode if len(assets) > 1 else SingleAssetNode).node_type

    # Surfaced on the frontend (asset cell face + candidate thumbnails) so a
    # user comparing variants can see which backend produced which one --
    # None for native execution (job.backend_id is never set there, see
    # dispatcher.select_backend's DispatchChoice(backend=None, ...)), which
    # is fine since native nodes already get their own "native" marker.
    backend_name = None
    if job.backend_id:
        backend = await db.get(Backend, job.backend_id)
        backend_name = backend.name if backend else None

    for asset_ref in assets:
        # projects/<project_id>/nodes/<node_id>/... -- see nodes.py's
        # upload_asset_to_node for why (project_id is already a parameter
        # here, no extra lookup needed).
        key = await storage.put_object(
            asset_ref.data, asset_ref.mime_type, prefix=f"projects/{project_id}/nodes/{asset_node.id}", kind=asset_ref.kind
        )
        asset_id = uuid.uuid4()
        meta = node_metadata.for_output(job.input_metadata, asset_ref, str(asset_id), getattr(instance, "managed_metadata", ()))
        if backend_name:
            meta["backend_name"] = backend_name
        if seed is not None:
            meta["seed"] = seed
        db.add(
            Asset(
                id=asset_id,
                node_id=asset_node.id,
                storage_key=key,
                mime_type=asset_ref.mime_type,
                kind=asset_ref.kind,
                selected=False,
                meta=meta,
            )
        )

    await google_budget.settle(db, node.id, assets)
    job.status = JobStatusEnum.done
    job.error = None
    job.progress = 100
    job.finished_at = datetime.now(UTC)
    await db.commit()
    await ws_manager.broadcast(
        project_id, {"type": "job", "job_id": str(job.id), "node_id": str(node.id), "status": "done", "progress": 100}
    )
    await ws_manager.broadcast(project_id, {"type": "node", "node_id": str(asset_node.id), "status": "running"})


async def _save_progress(job_id: str, pct: int, step: int, total: int) -> None:
    """Persists one progress tick through a session of its own, never
    run_variant_job's. on_progress runs inside the websocket listener task,
    which _wait_for_completion cancels the moment HTTP polling notices
    completion first -- and a commit on the shared session cancelled half-way
    left it either stuck in "prepared" state (the job then failed while
    attaching its already-finished result and sat in "running" forever) or
    rolled back with every object expired (run_variant_job's finally then
    couldn't read the backend id, skipped release_backend, and that backend
    was never picked again until a restart) -- 2026-09-26 incident. shield()
    lets a write that has started finish instead of being torn mid-transaction;
    the status guard stops one landing late from rewinding a finished job."""
    try:
        async with async_session_maker() as db:
            await db.execute(
                update(Job)
                .where(Job.id == job_id, Job.status == JobStatusEnum.running)
                .values(progress=pct, progress_step=step, progress_max=total)
            )
            await db.commit()
    except Exception:
        # Cosmetic -- the live value already goes out over the websocket, and
        # the listener dying over it would only cost the job its progress feed.
        logger.warning("couldn't persist progress for job %s", job_id, exc_info=True)


async def run_variant_job(job_id: str, exclude_backend_ids: list[str] | None = None) -> None:
    settings = get_settings()
    exclude = set(exclude_backend_ids or [])

    async with async_session_maker() as db:
        job = await db.get(Job, job_id)
        if job is None:
            return
        if job.status == JobStatusEnum.cancelled:
            # cancel_job (jobs.py's cancel endpoint) can mark a job cancelled
            # while it's still sitting pending/waiting_for_backend in this
            # in-process queue -- concurrency=4 worker loops share one FIFO,
            # so a batch of N variant jobs enqueued together can already have
            # several picked up before a Cancel click's own enqueue(cancel_job)
            # gets a worker slot, and a waiting_for_backend job re-enters this
            # function fresh on every delayed retry regardless of what
            # happened to it while it waited. Without this check, either path
            # would silently overwrite the cancellation back to "running" and
            # dispatch to a backend anyway -- cancel only ever stopped the one
            # job already that far along, not the rest of its own node's
            # batch (2026-07-18 incident).
            return
        node = await db.get(Node, job.node_id)
        track = await db.get(Track, node.track_id)
        project_id = str(track.project_id)
        effective = await resolve_effective_template(db, node)

        if effective is None:
            # No template chosen yet (or it/its native handler no longer
            # exists) -- unlike "no backend available right now", retrying
            # this can never succeed, so fail the job outright instead of
            # looping into waiting_for_backend forever.
            job.status = JobStatusEnum.error
            job.error = "no node type/template resolved for this node"
            job.finished_at = datetime.now(UTC)
            node.status = NodeStatus.error
            node.error = job.error
            await db.commit()
            await ws_manager.broadcast(
                project_id, {"type": "job", "job_id": str(job.id), "node_id": str(node.id), "status": "error", "error": job.error}
            )
            return

        choice = await dispatcher.select_backend(
            db,
            effective,
            mode=node.backend_mode,
            manual_backend_id=str(node.manual_backend_id) if node.manual_backend_id else None,
            exclude_backend_ids=exclude,
            use_api=node.use_api,
            node_id=str(node.id),
            job_id=str(job.id),
        )

        if choice is None:
            job.status = JobStatusEnum.waiting_for_backend
            await db.commit()
            # Requeue before anything else can fail: this re-poll is the only
            # thing keeping the job alive, and nothing ever looks for a
            # waiting_for_backend job that lost it (short of a restart).
            await job_queue.enqueue(
                run_variant_job, job_id, list(exclude), delay=settings.dispatch_poll_interval_seconds
            )
            await ws_manager.broadcast(
                project_id, {"type": "job", "job_id": str(job.id), "node_id": str(node.id), "status": "waiting_for_backend"}
            )
            return

        # Plain values, captured while every ORM object here is certainly still
        # loaded: from this point on the finally below must release this pick
        # whatever state `db` ends up in. A flush that dies half-way rolls the
        # session back and expires every object in it, so the finally used to
        # raise reading `choice.backend.id`, skip release_backend, and leave
        # the backend reading as busy -- never picked again until a restart
        # (2026-09-26 incident: asusi7 sat idle for hours while every job
        # queued up behind asusi9).
        backend_id = str(choice.backend.id) if choice.backend else None
        node_id = node.id
        succeeded = False

        async def _run() -> None:
            # A backend may be long-lived by nature (an agent working for many
            # minutes) and may not be safe to run twice (each run costs real
            # tokens): `job_timeout_s` replaces the global network-call budget and
            # `retryable = False` turns the automatic retries off.
            budget = getattr(choice.instance, "job_timeout_s", settings.job_timeout_seconds)
            agentic = getattr(choice.instance, "agentic", False)
            slot_metadata = {}
            resolved_inputs = await resolve_node_inputs(
                db, node, effective.param_schema, effective.defaults, by_reference=agentic,
                variant_index=job.variant_index, slot_metadata=slot_metadata,
                glb_slots=getattr(choice.instance, "glb_slots", ()),
            )
            job.input_metadata = node_metadata.merge(slot_metadata.values()) or None
            config = choice.capability.config if choice.capability else {}
            if getattr(choice.instance, "reads_node_metadata", False):
                config = {**config, "input_metadata": slot_metadata}
            used_seed = next(
                (resolved_inputs[f["name"]] for f in (effective.param_schema or {}).get("fields", []) if f.get("type") == "seed"),
                None,
            )
            if agentic:
                # Where the work belongs, for a backend that opens a chat about it.
                resolved_inputs["_task"] = {"node_id": str(node.id), "project_id": str(project_id), "job_id": job_id}
            external_job_id = await wait_with_timeout(
                choice.instance.submit(config, resolved_inputs),
                settings.job_timeout_seconds,
            )
            job.external_job_id = external_job_id
            await db.commit()

            if isinstance(choice.instance, ComfyUIBackend):

                async def on_progress(message: dict) -> None:
                    if message.get("type") != "progress":
                        return
                    data = message.get("data", {})
                    step = data.get("value", 0)
                    total = data.get("max") or 1
                    pct = min(100, int(100 * step / total))
                    # In memory only on this session's `job`. The DB copy goes
                    # through _save_progress's own session; see its docstring
                    # for why this one must never commit from here.
                    job.progress = pct
                    job.progress_step = step
                    job.progress_max = total
                    await asyncio.shield(_save_progress(job_id, pct, step, total))
                    await ws_manager.broadcast(
                        project_id,
                        {
                            "type": "job",
                            "job_id": str(job.id),
                            "node_id": str(node.id),
                            "status": "running",
                            "progress": pct,
                            "progress_step": step,
                            "progress_max": total,
                        },
                    )

                status = await _wait_with_stall_detection(choice.instance, external_job_id, on_progress)
            else:
                status = await wait_with_timeout(_poll_until_terminal(choice.instance, external_job_id), budget)

            if status == BackendJobStatus.cancelled:
                return
            if status == BackendJobStatus.error:
                detail = await choice.instance.error_detail(external_job_id)
                raise RuntimeError(detail or "backend reported execution error")

            await _materialize_job_result(db, job, node, effective, choice.instance, external_job_id, project_id, used_seed)

            # Logged only once the call actually succeeded and produced a
            # result -- a failed/timed-out attempt never reaches here, so
            # daily_limit's rolling count (dispatcher._backend_within_quota)
            # only ever reflects calls that really went out and got billed.
            if choice.capability is not None and choice.capability.execution_type == ExecutionType.api_call and choice.backend is not None:
                db.add(ApiUsageLog(backend_id=choice.backend.id, node_id=node.id))
                await db.commit()

        try:
            job.status = JobStatusEnum.running
            job.backend_id = choice.backend.id if choice.backend else None
            job.started_at = datetime.now(UTC)
            node.status = NodeStatus.running
            node.backend_used_id = choice.backend.id if choice.backend else None
            await db.commit()
            await ws_manager.broadcast(
                project_id,
                {"type": "job", "job_id": str(job.id), "node_id": str(node.id), "status": "running", "progress": 0},
            )

            # Run as its own Task (registered in _running_job_tasks) rather than
            # awaited inline, so cancel_job() can cancel *this specific job's*
            # work without touching the worker-loop task that's running it --
            # cancelling that instead would propagate into _worker_loop's own
            # `except asyncio.CancelledError: raise` and permanently cost one of
            # worker_concurrency's slots per cancellation.
            exec_task = asyncio.create_task(_run())
            _running_job_tasks[job_id] = exec_task
            await exec_task
            succeeded = True
        except asyncio.CancelledError:
            # Two different things land here identically: cancel_job()
            # cancelling exec_task directly (the case this exists for), and
            # job_queue.stop() cancelling the *worker-loop* task while it's
            # sitting right here awaiting exec_task -- asyncio propagates a
            # task's own cancellation into whatever inner task/future it's
            # currently awaiting, so both raise the same CancelledError at
            # this same line (verified empirically, not documented behavior
            # to take on faith). They must be told apart: a real cancel_job()
            # call already committed job.status = cancelled, from its own
            # session, before ever calling task.cancel() -- so re-checking
            # that from a fresh session (this session's own `job` is stale
            # from before the cancellation and must not be trusted here) is
            # an unambiguous way to know which one this was.
            async with async_session_maker() as check_db:
                fresh_job = await check_db.get(Job, job_id)
            if fresh_job is not None and fresh_job.status == JobStatusEnum.cancelled:
                # cancel_job() already committed job.status = cancelled and
                # already called _finalize_node_if_done, both from its own
                # session -- nothing left to record here. Deliberately not
                # re-raised (unlike the branch below): re-raising would
                # propagate into _worker_loop's own
                # `except asyncio.CancelledError: raise` and kill that loop
                # over an ordinary per-job cancel. Also deliberately skips
                # this function's own _finalize_node_if_done call further
                # down: this session's `job`/`node` were loaded before the
                # cancellation, so a query run through this same session's
                # identity map would still see this job as "running" and
                # wrongly conclude the node isn't finalized yet.
                logger.info("job %s cancelled mid-execution", job_id)
                return
            # Not cancel_job() -- most likely job_queue.stop() shutting the
            # worker loop down for a restart/deploy. Must propagate so
            # _worker_loop's own `except asyncio.CancelledError: raise`
            # actually stops it; swallowing here would leave that loop
            # spinning forever instead of shutting down, and
            # InProcessQueue.stop()'s own `gather` would then hang waiting
            # for a worker that was never going to finish.
            raise
        except Exception as exc:
            logger.exception("job %s failed", job_id)
            # Whatever failed may have taken `db` down with it (a flush that
            # died half-way leaves the session unusable until rolled back), and
            # committing on top of that raised again and left the job in
            # "running" forever with no retry queued. Start from a clean
            # transaction and re-read the row -- which is gone altogether if
            # the node was deleted while this job ran.
            await db.rollback()
            job = await db.get(Job, job_id)
            if job is None:
                return
            job.retries += 1
            job.error = str(exc)
            if job.retries <= settings.max_retries and getattr(choice.instance, "retryable", True):
                job.status = JobStatusEnum.pending
                await db.commit()
                # A stall/timeout means this backend was slow, not necessarily
                # broken -- unlike a real execution error, don't exclude it. In
                # a single-backend setup, excluding here left nothing else to
                # pick, and the job sat in waiting_for_backend forever instead
                # of ever retrying (see the 2026-07-13 incident). Retries are
                # still capped by max_retries, so a backend that's actually
                # dead still ends in a terminal error rather than looping.
                # httpx.TransportError (ReadTimeout, ConnectError, ...) is not
                # a subclass of the builtin TimeoutError, so a transient
                # network blip during polling used to slip past this guard
                # and exclude the backend anyway (2026-07-14 recurrence).
                if backend_id and not isinstance(exc, (TimeoutError, httpx.TransportError)):
                    exclude.add(backend_id)
                await job_queue.enqueue(run_variant_job, job_id, list(exclude))
                return
            job.status = JobStatusEnum.error
            job.finished_at = datetime.now(UTC)
            await db.commit()
            await ws_manager.broadcast(
                project_id,
                {"type": "job", "job_id": job_id, "node_id": str(node_id), "status": "error", "error": str(exc)},
            )
        finally:
            # Always pop, on every exit including cancellation -- otherwise a
            # completed/cancelled job_id would keep pointing at a dead Task
            # object forever, and a later job that happens to land on the
            # same job_id (shouldn't happen, but this is cheap insurance)
            # would find a stale, already-finished entry.
            _running_job_tasks.pop(job_id, None)
            # Closes the timing sample the next variant of this same batch gets
            # placed against (core/dispatch_stats.py). In a finally, and on
            # every exit including the retry `return` above, so a backend can
            # never be left holding a phantom in-flight job that would make it
            # read as busy forever. Only plain values from here on, never an
            # ORM attribute -- see backend_id above.
            if backend_id:
                dispatch_stats.note_finish(backend_id, job_id, succeeded=succeeded)
                # Used to release right after submit() -- as soon as ComfyUI's
                # own /queue reflected this job, dispatcher.capacity() could be
                # trusted again. But capacity() only reads that live /queue, so
                # it already reports a ComfyUI backend as free the instant
                # execution finishes server-side -- before result() has
                # actually downloaded the output (a big one, e.g. an 8K
                # upscale, can take a while). That let a second job land on the
                # same backend while the first was still downloading, and the
                # two competing for the same box's bandwidth/CPU was enough to
                # trip result()'s own httpx timeout, which then retried the
                # first job from scratch even though ComfyUI itself had
                # already finished it (2026-08-14 incident). Releasing here
                # instead -- once this job is truly done, one way or another --
                # keeps the backend reserved for the whole submit-through-
                # download span, not just until submission.
                await dispatcher.release_backend(backend_id)

        await _finalize_node_if_done(db, node_id, project_id)


async def _finalize_node_if_done(db, node_id, project_id: str) -> None:
    result = await db.execute(select(Job).where(Job.node_id == node_id))
    jobs = list(result.scalars().all())
    if not jobs or any(j.status in (JobStatusEnum.pending, JobStatusEnum.running, JobStatusEnum.waiting_for_backend) for j in jobs):
        return

    await google_budget.release(db, node_id)
    node = await db.get(Node, node_id)
    any_done = any(j.status == JobStatusEnum.done for j in jobs)
    any_error = any(j.status == JobStatusEnum.error for j in jobs)

    # enqueue_node_job wipes this node's OLD Job rows on every fresh
    # "Generate" click (see its own comment -- stops progress bars from
    # piling up across repeated runs), so `jobs` here only ever reflects
    # the CURRENT click's own batch, never history. Without this check, a
    # later click whose own variants all fail would look identical to "this
    # workflow has never succeeded" and overwrite an already-materialized,
    # perfectly good result with an error status -- the underlying Asset
    # was never touched, but the node/asset_node status lied about it
    # (2026-07-20 incident: a paid Gemini result got hidden this way after
    # an unrelated later ComfyUI attempt failed on the same node).
    existing_outputs = await own_output_nodes(db, node.id)
    asset_node = existing_outputs[-1] if existing_outputs else None
    has_prior_content = False
    if asset_node is not None:
        content = await db.execute(select(Asset.id).where(Asset.node_id == asset_node.id).limit(1))
        has_prior_content = content.scalar_one_or_none() is not None

    if any_done or has_prior_content:
        node.status = NodeStatus.done
        node.error = None
    elif any_error:
        node.status = NodeStatus.error
        errors = list(dict.fromkeys(j.error for j in jobs if j.status == JobStatusEnum.error and j.error))
        node.error = "\n".join(errors) if errors else "all variants failed"
    else:
        # Every variant was cancelled before any of them produced a result --
        # a deliberate stop (see cancel_job), not a failure, so this doesn't
        # get badged as an error the way an all-failed run does.
        node.status = NodeStatus.discarded
        node.error = None

    # Flip the paired output asset-node's status alongside the workflow node
    # that feeds it -- it only exists once at least one variant produced a
    # result (asset_node/existing_outputs already computed above). The
    # newest of the workflow's own outputs (own_output_nodes is oldest-
    # first) is the one this run actually touched -- created fresh, or
    # (native's overwrite / ComfyUI's append-to-picker) reused in place, so
    # it's never anything but the last element regardless of which of
    # _get_or_create_output_asset_node's paths ran.
    if asset_node is not None:
        asset_node.status = node.status
        asset_node.error = "source workflow failed" if node.status == NodeStatus.error else None

    await db.commit()
    await ws_manager.broadcast(project_id, {"type": "node", "node_id": str(node_id), "status": node.status.value, "error": node.error})
    if asset_node is not None:
        await ws_manager.broadcast(project_id, {"type": "node", "node_id": str(asset_node.id), "status": asset_node.status.value, "error": asset_node.error})

    # Not on `discarded` -- that's every variant being deliberately cancelled,
    # the generation equivalent of the agent-chat "stopped" status that's
    # likewise excluded from push (app/core/push.py's counterpart hook is
    # agent_runner's Chat.set_status).
    if node.status in (NodeStatus.done, NodeStatus.error):
        project = await db.get(Project, project_id)
        title = project.name if project else "ComfyUI Orchestrator"
        body = "Generation finished." if node.status == NodeStatus.done else "Generation failed."
        await push.send_to_all(db, title, body, "/")
        await node_watch.notify_finished(node.id, node.status.value, node.error)


async def _fail_orphaned_job(db, job: Job, project_id: str, reason: str) -> None:
    """The fallback outcome recover_orphaned_jobs always had: nothing external
    to check (or reconnecting to what should be there failed), so unblock the
    cell by marking the job/node errored -- same as before this function grew
    a real-recovery path."""
    job.status = JobStatusEnum.error
    job.error = reason
    job.finished_at = datetime.now(UTC)
    node = await db.get(Node, job.node_id)
    if node and node.status in (NodeStatus.queued, NodeStatus.running):
        node.status = NodeStatus.error
        node.error = reason
    await db.commit()
    await ws_manager.broadcast(
        project_id, {"type": "job", "job_id": str(job.id), "node_id": str(job.node_id), "status": "error", "error": reason}
    )
    await node_watch.notify_finished(job.node_id, "error", reason)


async def _ignore_progress(message: dict) -> None:
    """on_progress for paths that don't mirror progress into the DB."""


async def _reconnect_job_backend(db, job: Job, node: Node, effective, project_id: str):
    """Returns a JobBackend instance capable of resuming an in-flight job after
    a server restart, or None if this backend has no external state to recover.
    Any backend declaring `recoverable = True` (ComfyUIBackend, AgentTaskBackend,
    or future external async backends) is handled uniformly here."""
    if effective is None or job.external_job_id is None:
        return None
    if effective.is_native:
        if effective.native is None or not getattr(effective.native.backend_cls, "recoverable", False):
            return None
        instance = effective.native.backend_cls()
        reconnect = getattr(instance, "reconnect", None)
        if reconnect is not None:
            await reconnect(job.external_job_id, node_id=str(node.id), project_id=project_id)
        return instance
    if job.backend_id is None:
        return None
    instance = await dispatcher.reconnect_instance(db, str(job.backend_id), effective.node_type_slug)
    if instance is None or not getattr(instance, "recoverable", False):
        return None
    return instance


async def materialize_late_agent_result(
    job_id: str, task_id: str, asset_ids: list[str], message: str, *, allow_replace: bool = False
) -> None:
    """Delivers an agent_task result to a job that is no longer being polled by
    run_variant_job / _resume_orphaned_job (e.g. it previously failed with an
    error after a restart or interrupted turn, was claimed in_current_chat, or
    is already done and being replaced). Reuses _materialize_job_result and
    _finalize_node_if_done so output binding, temporary-export cleanup, WS
    broadcasts, push, and node_watch all behave identically to a normal run."""
    deadline = asyncio.get_running_loop().time() + 5.0
    while job_id in _running_job_tasks and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.05)

    async with async_session_maker() as db:
        job = await db.get(Job, job_id)
        if job is None:
            raise LookupError("job no longer exists")
        if job.status == JobStatusEnum.done and not allow_replace:
            raise RuntimeError("this task is already done")
        if job.status == JobStatusEnum.cancelled:
            raise RuntimeError("this task was cancelled")
        if job.status == JobStatusEnum.running and job_id in _running_job_tasks:
            raise RuntimeError("this task is still actively running; retry in a moment")
        node = await db.get(Node, job.node_id)
        if node is None or node.status == NodeStatus.discarded:
            raise LookupError("node no longer exists")
        track = await db.get(Track, node.track_id)
        if track is None:
            raise LookupError("track no longer exists")
        project_id = str(track.project_id)
        effective = await resolve_effective_template(db, node)
        if effective is None or not effective.is_native or effective.native is None:
            raise LookupError("node is not a native agent task")
        instance = effective.native.backend_cls()
        assets = await instance.collect_assets(task_id, asset_ids, message)
        if not assets:
            raise RuntimeError("none of the supplied assets could be loaded")
        await _materialize_job_result(db, job, node, effective, instance, task_id, project_id, assets=assets)
        await _finalize_node_if_done(db, node.id, project_id)


async def _resume_orphaned_job(job_id: str) -> None:
    """Background continuation for an orphaned job recover_orphaned_jobs found
    still genuinely in flight on its backend (ComfyUI, comfy-agent-runner, etc.)
    -- waits for completion, then finishes it exactly like a normal run.
    Doesn't resubmit anything; only reconnects and waits."""
    async with async_session_maker() as db:
        job = await db.get(Job, job_id)
        if job is None or job.status != JobStatusEnum.running:
            return
        node = await db.get(Node, job.node_id)
        track = await db.get(Track, node.track_id) if node else None
        if node is None or track is None:
            return
        project_id = str(track.project_id)
        effective = await resolve_effective_template(db, node)
        instance = await _reconnect_job_backend(db, job, node, effective, project_id)
        if effective is None or instance is None or job.external_job_id is None:
            await _fail_orphaned_job(db, job, project_id, "backend no longer available after restart")
            await _finalize_node_if_done(db, node.id, project_id)
            return

        settings = get_settings()
        budget = getattr(instance, "job_timeout_s", settings.job_timeout_seconds)

        async def _wait_and_finish() -> None:
            # Same watchdog as the normal dispatch path -- a 3D generation can
            # run for close to an hour, and an agent task has no time limit.
            if isinstance(instance, ComfyUIBackend):
                status = await _wait_with_stall_detection(instance, job.external_job_id, _ignore_progress)
            else:
                status = await wait_with_timeout(_poll_until_terminal(instance, job.external_job_id), budget)
            if status == BackendJobStatus.cancelled:
                return
            if status == BackendJobStatus.error:
                detail = await instance.error_detail(job.external_job_id)
                raise RuntimeError(detail or "backend reported execution error")
            await _materialize_job_result(db, job, node, effective, instance, job.external_job_id, project_id)

        try:
            exec_task = asyncio.create_task(_wait_and_finish())
            _running_job_tasks[job_id] = exec_task
            await exec_task
        except asyncio.CancelledError:
            async with async_session_maker() as check_db:
                fresh_job = await check_db.get(Job, job_id)
            if fresh_job is not None and fresh_job.status == JobStatusEnum.cancelled:
                logger.info("resumed job %s cancelled mid-execution", job_id)
                return
            raise
        except Exception as exc:
            logger.exception("resumed orphaned job %s failed", job_id)
            await db.rollback()
            job = await db.get(Job, job_id)
            if job is None:
                return
            await _fail_orphaned_job(db, job, project_id, str(exc))
        finally:
            _running_job_tasks.pop(job_id, None)

        await _finalize_node_if_done(db, node.id, project_id)


async def recover_orphaned_jobs() -> None:
    """The in-process job queue (app/core/queue.py) starts every boot with zero
    tasks -- a job left mid-flight by a previous process (crash, dev --reload,
    or a deploy restart) has nothing left to resume it.

    Called once at startup, before job_queue.start() and before HTTP/MCP begins
    serving. Any running job with an `external_job_id` whose backend declares
    `recoverable = True` (ComfyUIBackend, AgentTaskBackend, etc. -- separate
    processes that survive an API restart) is reconnected here. Non-recoverable
    backends (synchronous ApiBackend/NativeBackend) and jobs that had not yet
    reached submit() fall back to "orphaned by server restart"."""
    async with async_session_maker() as db:
        result = await db.execute(
            select(Job).where(Job.status.in_((JobStatusEnum.pending, JobStatusEnum.running, JobStatusEnum.waiting_for_backend)))
        )
        jobs = list(result.scalars().all())
        if not jobs:
            return

        recovered = 0
        resumed = 0
        failed = 0

        for job in jobs:
            node = await db.get(Node, job.node_id)
            track = await db.get(Track, node.track_id) if node else None
            project_id = str(track.project_id) if track else None

            if google_batch.is_batch_job(job):
                continue  # waits on Google; google_batch.worker carries it on
            if node_metadata.is_self_run(job.input_metadata):
                # Claimed by an interactive chat: the chat owns it and will call
                # finish_task(task_id=node_id, ...) when ready. Leave it running.
                continue
            recoverable = (
                job.status == JobStatusEnum.running
                and job.external_job_id is not None
                and node is not None
                and project_id is not None
            )
            if not recoverable:
                if project_id is not None:
                    await _fail_orphaned_job(db, job, project_id, "orphaned by server restart")
                    await _finalize_node_if_done(db, node.id, project_id)
                failed += 1
                continue

            try:
                effective = await resolve_effective_template(db, node)
                instance = await _reconnect_job_backend(db, job, node, effective, project_id)
                if effective is None or instance is None:
                    await _fail_orphaned_job(db, job, project_id, "orphaned by server restart")
                    await _finalize_node_if_done(db, node.id, project_id)
                    failed += 1
                    continue

                status = await instance.status(job.external_job_id)
                if status == BackendJobStatus.done:
                    await _materialize_job_result(db, job, node, effective, instance, job.external_job_id, project_id)
                    await _finalize_node_if_done(db, node.id, project_id)
                    recovered += 1
                elif status == BackendJobStatus.error:
                    detail = await instance.error_detail(job.external_job_id)
                    await _fail_orphaned_job(db, job, project_id, detail or "backend reported execution error")
                    await _finalize_node_if_done(db, node.id, project_id)
                    failed += 1
                else:
                    # Still genuinely in flight on the backend -- resume
                    # waiting on it in the background instead of deciding
                    # anything about it here (this loop shouldn't block
                    # server startup on a long poll). Not yet terminal, so no
                    # _finalize_node_if_done call -- _resume_orphaned_job does
                    # that itself once it actually reaches an outcome.
                    await job_queue.enqueue(_resume_orphaned_job, str(job.id))
                    resumed += 1
            except Exception:
                logger.exception("couldn't reconnect orphaned job %s to its backend", job.id)
                await _fail_orphaned_job(db, job, project_id, "orphaned by server restart")
                await _finalize_node_if_done(db, node.id, project_id)
                failed += 1

        logger.warning(
            "orphaned job recovery: %d reconnected as done, %d resumed in background, %d failed/unrecoverable (of %d total)",
            recovered,
            resumed,
            failed,
            len(jobs),
        )


async def cancel_job(job_id: str) -> None:
    async with async_session_maker() as db:
        job = await db.get(Job, job_id)
        if job is None or job.status not in (JobStatusEnum.running, JobStatusEnum.pending, JobStatusEnum.waiting_for_backend):
            return
        node = await db.get(Node, job.node_id)
        track = await db.get(Track, node.track_id)

        job.status = JobStatusEnum.cancelled
        job.finished_at = datetime.now(UTC)
        await db.commit()
        await ws_manager.broadcast(str(track.project_id), {"type": "job", "job_id": str(job.id), "node_id": str(node.id), "status": "cancelled"})

        # Stop run_variant_job's own in-flight Task directly, rather than only
        # hoping the /interrupt call below (best-effort, and simply ignored by
        # a wedged or merely slow-to-react backend) eventually makes status()
        # polling notice -- see _running_job_tasks' docstring for the incident
        # this fixes. Done before that possibly-slow HTTP call so the
        # worker_concurrency slot this job was holding frees up immediately
        # rather than waiting on it too.
        task = _running_job_tasks.get(job_id)
        if task and not task.done():
            task.cancel()

        if job.backend_id and job.external_job_id:
            backend = await db.get(Backend, job.backend_id)
            if backend and backend.base_url:
                try:
                    await ComfyUIBackend(base_url=backend.base_url).cancel(job.external_job_id)
                except Exception:
                    logger.warning("cancel failed for job %s on backend %s", job_id, backend.id, exc_info=True)
        elif job.external_job_id and not node_metadata.is_self_run(job.input_metadata):
            # No backend row: a native node. Most finish inside submit() and have
            # nothing to stop, but one with work in flight (an agent task, whose
            # agent would otherwise keep running -- and spending -- after the node
            # reads "cancelled") has to be told. Self-run tasks share the person's
            # interactive chat, so cancelling the node must not stop the chat.
            effective = await resolve_effective_template(db, node)
            if effective is not None and effective.is_native:
                try:
                    await effective.native.backend_cls().cancel(job.external_job_id)
                except Exception:
                    logger.warning("cancel failed for native job %s", job_id, exc_info=True)

        await _finalize_node_if_done(db, node.id, str(track.project_id))
