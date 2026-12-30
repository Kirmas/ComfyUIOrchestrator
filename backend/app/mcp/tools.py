"""MCP tools -- the agent-facing surface of the orchestrator.

Granularity is the node, never the grid and never a raw ComfyUI job: the
pipeline is step-sequential by construction (a column can't start before the
one before it has settled), and the agent doesn't care what ComfyUI is doing,
only what a node produces.

Almost every tool here is a thin call into this app's own REST API through
app/mcp/client.py, so the routes' validation stays the single source of truth
instead of being mirrored (and drifting) here.
"""
import asyncio
import json
import base64
import io
import mimetypes
import re
import uuid
from pathlib import Path
from typing import Literal

from PIL import Image as PILImage
from sqlalchemy import select

from app.core.asset_preview import _decode_semaphore
from app.core.node_types import slot_fields
from app.core import google_budget, google_nodes, video_info
from app.core import tripo_jobs as studio
from app.core import node_watch
from app.api.routes.agent_chats import CHAT_ID_RE, ask_person
from app.api.routes.design_docs import REF_PATTERN
from app.core import markdown_sections
from app.db.base import async_session_maker
from app.db.models import Asset, Node
from app.core.storage import get_storage
from app.mcp.client import get_client, raise_for_api_error
from app.mcp.server import mcp_server

# Terminal node states -- await_node stops on any of these.
_TERMINAL = {"done", "error", "discarded"}


async def _get(path: str, **params):
    async with get_client() as client:
        r = await client.get(path, params=params or None)
        raise_for_api_error(r)
        return r.json()


async def _post(path: str, payload: dict | None = None):
    async with get_client() as client:
        r = await client.post(path, json=payload if payload is not None else {})
        raise_for_api_error(r)
        return r.json() if r.content else None


async def _patch(path: str, payload: dict):
    async with get_client() as client:
        r = await client.patch(path, json=payload)
        raise_for_api_error(r)
        return r.json() if r.content else None


async def _put(path: str, payload: dict):
    async with get_client() as client:
        r = await client.put(path, json=payload)
        raise_for_api_error(r)
        return r.json() if r.content else None


async def _delete_json(path: str):
    async with get_client() as client:
        r = await client.delete(path)
        raise_for_api_error(r)
        return r.json() if r.content else None


async def _delete(path: str) -> None:
    async with get_client() as client:
        r = await client.delete(path)
        raise_for_api_error(r)


@mcp_server.tool()
async def tripo_list_model_assets() -> dict:
    """Read the connected Tripo Studio MCP model catalogue, using its default page."""
    return studio.metadata_only(await _get("/api/tripo/models"))


# ---------- projects / tracks ----------
@mcp_server.tool()
async def list_projects() -> list[dict]:
    """List all projects (id, name, start_kind, category_id). category_id is
    the folder it's filed under on the projects page (see
    list_project_categories); null = top level."""
    return await _get("/api/projects")


@mcp_server.tool()
async def list_project_categories() -> list[dict]:
    """The projects page's folders (id, name, parent_id -- they nest; null
    parent = top level). Organisation only: nothing in a grid reads them."""
    return await _get("/api/project-categories")


@mcp_server.tool()
async def create_project(name: str, category_id: str | None = None) -> dict:
    """Create an empty project, optionally filed under a category from
    list_project_categories. It has no tracks yet -- call create_track next."""
    return await _post("/api/projects", {"name": name, "category_id": category_id})


@mcp_server.tool()
async def get_project_recipe(project_id: str, dashboard_id: str | None = None) -> dict:
    """Read a project step by step: ordered tracks, the nodes at each step with
    their params, plus which cells are occupied or blocked by a spanning card.

    Call this before creating nodes -- create_node needs a concrete
    (track_id, step_index) and a collision is a hard error.

    Any asset node here with a non-null `subgraph_dashboard_id` is a smart
    pointer into its own separate grid ("sub-dashboard") -- pass that value
    as `dashboard_id` in a second call to read the nested grid the same way
    (its own tracks/steps/spans, not a filter over this one). `project_id`
    stays the same top-level project either way.
    """
    params = {"dashboard_id": dashboard_id} if dashboard_id else {}
    return await _get(f"/api/projects/{project_id}/recipe", **params)


@mcp_server.tool()
async def list_tracks(project_id: str, dashboard_id: str | None = None) -> list[dict]:
    """Tracks (grid rows) of a project, already in top-to-bottom order.

    Pass a sub-dashboard's id (from an asset node's `subgraph_dashboard_id`,
    see get_project_recipe) to list that nested grid's own tracks instead of
    the main grid's.
    """
    params = {"dashboard_id": dashboard_id} if dashboard_id else {}
    return await _get(f"/api/projects/{project_id}/tracks", **params)


@mcp_server.tool()
async def create_track(
    project_id: str, after_track_id: str | None = None, place_at_head: bool = False, dashboard_id: str | None = None
) -> dict:
    """Add a row. Placement is relative: after a given track, at the head, or
    (default) appended at the bottom -- there is no numeric row index.

    dashboard_id omitted adds to the project's main grid; pass a
    sub-dashboard's id (see get_project_recipe) to add a row inside that
    nested grid instead. Omit it when after_track_id is set -- the new row
    joins whichever scope that track is already in."""
    payload: dict = {"project_id": project_id, "place_at_head": place_at_head}
    if after_track_id:
        payload["after_track_id"] = after_track_id
    if dashboard_id:
        payload["dashboard_id"] = dashboard_id
    return await _post("/api/tracks", payload)


# ---------- nodes ----------
@mcp_server.tool()
async def list_node_types() -> list[dict]:
    """Which node types exist (DB-backed template.* and built-in native.*): a
    short index only. `inputs` names the image/file slots -- their number is how
    many rows the node spans. Before setting params, read the type's exact
    fields with get_node_type_description(node_type)."""
    out = []
    for t in await _get("/api/node-templates"):
        text = " ".join((t.get("description") or "").split())
        out.append({
            "node_type": t["node_type"],
            "name": t["name"],
            "category": t.get("category") or "",
            "description": text if len(text) <= 160 else text[:159] + "…",
            "inputs": [f["name"] for f in slot_fields(t.get("param_schema"))],
        })
    return out


def _slug(node_type: str) -> str:
    """Accept both the bare slug and a node's "native.x" / "template.x" type."""
    prefix, _, key = node_type.partition(".")
    return key if key and prefix in ("native", "template") else node_type


@mcp_server.tool()
async def get_node_type_description(node_type_slug: str) -> dict:
    """A node type's param `fields` (the exact names set_node_params/create_node
    take -- unknown ones are refused), what it does, its prompt writing
    instructions/guide (prompt_instruction) if defined, plus the facts it was derived from (model, LoRAs, image inputs, prompt)
    -- shown per backend where they differ."""
    return await _get(f"/api/node-templates/by-slug/{_slug(node_type_slug)}/description")


@mcp_server.tool()
async def get_node_type_prompt_instruction(node_type_slug: str) -> dict:
    """Prompt writing instructions and guidelines for a node type (e.g. required
    prompt format, sections, syntax, role labels like <Picture 1>, <Subject 1>)."""
    return await _get(f"/api/node-templates/by-slug/{_slug(node_type_slug)}/prompt-instruction")


@mcp_server.tool()
async def set_node_type_prompt_instruction(node_type_slug: str, prompt_instruction: str | None) -> dict:
    """Update or set the prompt writing instructions/guide for a node type."""
    return await _patch(
        f"/api/node-templates/by-slug/{_slug(node_type_slug)}/prompt-instruction",
        {"prompt_instruction": prompt_instruction},
    )


@mcp_server.tool()
async def get_node_type_defaults(node_type_slug: str) -> dict:
    """One node type's baked defaults -- deliberately not part of
    list_node_types (see its own docstring): a "fixed" image/file field's
    value lives here as base64 and can be megabytes."""
    return await _get(f"/api/node-templates/by-slug/{_slug(node_type_slug)}/defaults")


@mcp_server.tool()
async def write_agent_description(node_type_slug: str, description: str, source_length: int) -> dict:
    """Replace a long auto description with a shorter reading of the same
    thing, so the next reader doesn't have to wade through the original.

    `source_length` is the character count of whatever was actually read to
    write it (a workflow graph, a baked prompt, the existing description). The
    write is refused unless the summary really is shorter, and a hand-written
    description is never overwritten.
    """
    return await _post(
        f"/api/node-templates/by-slug/{_slug(node_type_slug)}/agent-description",
        {"description": description, "source_length": source_length},
    )


def _positional_inputs_only(inputs: list[dict] | None) -> list[dict]:
    """An agent may reorder a node's slots (cell_index) but never pull in an
    asset that does not sit in the cell before the node (explicit): it hides
    the real wiring from the grid. Put the picture in the previous column."""
    for entry in inputs or []:
        if (entry or {}).get("type", "cell_index") != "cell_index":
            raise ValueError(
                "Only {\"type\":\"cell_index\",\"index\":N} inputs are allowed. "
                "To feed an image, place it in a cell before the node "
                "(an asset or a refasset in the previous column) and use its "
                "row offset as the index."
            )
    return inputs or []


@mcp_server.tool()
async def create_node(
    track_id: str,
    step_index: int,
    node_type: str,
    params: dict | None = None,
    kind: str = "workflow",
    inputs: list[dict] | None = None,
) -> dict:
    """Create a node at one cell.

    `inputs` (optional) binds the node's image slots, one entry per slot in
    order: {"type":"cell_index","index":N} reads the asset N rows below the
    node's own row in the previous column (0 = same row, the default for a
    slot with no entry). Only cell_index is accepted: the image must sit in
    a cell before the node.
    See set_node_inputs.

    Each cell (track_id, step_index) holds at most one node. If a node already
    exists in this cell, this call will fail with 409. Use delete_node or
    set_node_params if you need to replace or update an existing node.

    For native.agent_task, omitting params.provider automatically uses the
    calling chat's own provider (change it later with set_node_params).

    Column kind (asset vs workflow) alternates project-wide and is dictated by
    step_index, not by `kind` -- only the very first node in a project uses it
    to fix the pattern.
    """
    node_params = dict(params or {})
    if node_type == "native.agent_task" and not (node_params.get("provider") or "").strip():
        caller_chat = _tripo_chat()
        if caller_chat:
            from app.core.agent_task import chat_provider

            provider = await chat_provider(caller_chat)
            if provider:
                node_params["provider"] = provider
    return await _post(
        "/api/nodes",
        {
            "track_id": track_id,
            "step_index": step_index,
            "kind": kind,
            "node_type": node_type,
            "params": node_params,
            "inputs": _positional_inputs_only(inputs),
        },
    )


@mcp_server.tool()
async def get_node(node_id: str) -> dict:
    """Read one node: status, params, inputs, node_type, error."""
    return await _get(f"/api/nodes/{node_id}")


@mcp_server.tool()
async def set_node_params(node_id: str, params: dict) -> dict:
    """Replace a node's params (prompts exposed as grid-editable fields,
    sampler settings, etc.). For a workflow's *baked* prompt use set_prompt.
    Field names come from get_node_type_description(node_type)["fields"]."""
    return await _patch(f"/api/nodes/{node_id}", {"params": params})


@mcp_server.tool()
async def set_node_inputs(node_id: str, inputs: list[dict]) -> dict:
    """Rebind a workflow node's image/file slots without moving anything.

    `inputs` REPLACES the whole list, one entry per slot in slot order:
      {"type": "cell_index", "index": N}  -- the asset in the previous column,
          N rows below this node's own row (slot 0 -> index 0, slot 1 -> 1 ...
          is the default; use e.g. [{"index":1},{"index":0}] to swap them);
    Only cell_index is accepted; "explicit" is rejected (place the image in
    the previous column instead).
    Read the current value with get_node first so you keep the other slots.
    """
    return await _patch(f"/api/nodes/{node_id}", {"inputs": _positional_inputs_only(inputs)})


@mcp_server.tool()
async def set_node_exclude_from_preview(node_id: str, exclude: bool) -> dict:
    """Show or hide an asset node from its parent container dashboard's collage preview.

    Set `exclude=True` on helper/reference cells (e.g. Chart_*, Front/Back/Left/Right)
    so only the hero asset (e.g. the 3D mesh) appears on the container's cover.
    """
    return await _patch(f"/api/nodes/{node_id}", {"exclude_from_dashboard_preview": exclude})


@mcp_server.tool()
async def move_node(
    node_id: str,
    track_id: str | None = None,
    step_index: int | None = None,
) -> dict:
    """Move a node to another free cell.

    - Regular nodes can move within the SAME dashboard/grid scope only.
    - Container pointers (`asset.subgraph`, even human-created ones) can also
      be moved into another container in the same project as lossless
      restructuring, as long as the move wouldn't put a container's main
      pointer inside itself or its own subtree (and the target column is an
      asset column).
    - To show a regular asset inside another sub-dashboard without moving or
      deleting it, use `link_reference_asset`.
    """
    payload = {k: v for k, v in {"track_id": track_id, "step_index": step_index}.items() if v is not None}
    return await _patch(f"/api/nodes/{node_id}", payload)


@mcp_server.tool()
async def delete_node(node_id: str) -> dict:
    """Delete a node from the grid that was created by an agent.

    Only nodes marked as agent-created (is_agent_created=True) can be deleted.
    If the user has reviewed the node and removed the agent mark (or if the node
    was created by a human), deletion is refused.
    For workflow nodes, any generated output nodes will also be deleted,
    provided none of them were verified/unmarked by the user.
    """
    await _delete(f"/api/nodes/{node_id}?require_agent_created=true")
    return {"deleted": True, "node_id": node_id}


@mcp_server.tool()
async def list_chat_attachments(chat_id: str) -> dict:
    """List original user-uploaded and generated images attached to an Agent chat.

    Returns opaque attachment names, MIME types, sizes and source, without
    bytes or filesystem paths. Use import_chat_attachment to put one in a grid.
    """
    return await _get(f"/api/agent-chats/{chat_id}/attachments")


@mcp_server.tool()
async def import_chat_attachment(chat_id: str, name: str, node_id: str) -> dict:
    """Copy an original chat attachment into an existing asset-kind grid node.

    Works for pictures uploaded by the person and generated by any provider.
    First call list_chat_attachments for the exact name. No shell, local file
    paths, base64 or filesystem permission changes are needed. For a subgraph,
    upload into an asset node inside it, then set_dashboard_result as usual.
    """
    return await _post(f"/api/agent-chats/{chat_id}/import-attachment", {"name": name, "node_id": node_id})


@mcp_server.tool()
async def create_upload_ticket(
    node_id: str | None = None,
    project_id: str | None = None,
    dashboard_id: str | None = None,
    max_files: int = 20,
    minutes: int = 30,
) -> dict:
    """Get a temporary upload URL for putting many/large files from YOUR machine
    into the app -- no token, no base64, no tokens spent on bytes.

    Two modes:
    - `project_id` (+ optional `dashboard_id` for a sub-dashboard): every file
      you send gets its OWN NEW ROW at the bottom of that grid, with an asset
      cell named after the file. Use this for "upload this whole folder".
    - `node_id`: every file becomes another picture inside that one asset cell.

    Returns `path`; in a shell on the machine where the files are, run once per
    file: `curl -X POST -F "file=@Quill_BaseColor.png" http://<same host:port
    you reached this MCP server on><path>` -- the reply is the asset (its
    `node_id` is the new cell). The ticket expires after `minutes` (max 120) or
    `max_files` (max 500) successful uploads, and is lost on a server restart."""
    return await _post("/api/upload-tickets", {"node_id": node_id, "project_id": project_id,
                                               "dashboard_id": dashboard_id, "max_files": max_files, "minutes": minutes})


@mcp_server.tool()
async def upload_reference_image(
    node_id: str,
    image_base64: str | None = None,
    file_path: str | None = None,
    filename: str = "upload.png",
    mime_type: str = "image/png",
) -> dict:
    """Upload image bytes as a brand-new asset owned by an asset-kind node.

    For Agent chat attachments (user uploads or generated images), use
    list_chat_attachments + import_chat_attachment instead. Server-side
    file_path cannot read the runner's private home directories.

    For anything but a small/thumbnail-sized file, don't call this tool at
    all -- multipart-POST it yourself, directly, to
    `/api/nodes/{node_id}/upload-asset` (form field name `file`) on the exact
    same host:port you reached this MCP server through, with the same bearer
    token you're already using for this call. This app's REST API and its MCP
    server are one process on one port (see CLAUDE.md's MCP section) -- there
    is no separate host, port, or credential to go find first, on this
    machine or any other one on the network. Bytes sent that way never pass
    through this tool call, or any MCP call, at all -- so there's no context
    cost regardless of file size or how many you're sending.
    Example: `curl -X POST -H "Authorization: Bearer <token>" -F "file=@Chart_Gambeson.png" http://<same-host>/api/nodes/<node_id>/upload-asset`

    This tool exists for the two cases where that isn't the better option:
    - `image_base64` -- bytes that only exist in the caller's own context
      (e.g. freshly generated pixels with nothing written to disk anywhere).
      Inlining a real file this way costs the *caller's* own tokens: a 2 MB
      PNG is ~2.9 MB of base64 text, easily hundreds of thousands of tokens
      for one image -- fine for something small, a real mistake for a batch
      of full-resolution source images.
    - `file_path` -- only if whatever is calling this tool happens to share a
      filesystem with this orchestrator process itself (e.g. both running on
      its own box). This server reads that path directly; only the path
      string crosses into the call. Not useful, and will just fail with a
      "does not exist" error, if the file actually lives on a different
      machine than this server -- use the direct POST above in that case, not
      this parameter.

    `filename`/`mime_type` only apply to the `image_base64` path; `file_path`
    uses its own name and a sniffed content type instead.

    To point a cell at an image that already exists elsewhere *in this app*,
    use link_reference_asset instead -- that stores a pointer rather than a
    copy either way.
    """
    if (file_path is None) == (image_base64 is None):
        raise RuntimeError("Pass exactly one of file_path or image_base64, not both and not neither.")

    if file_path is not None:
        path = Path(file_path)
        if not path.is_file():
            raise RuntimeError(f"file_path does not exist or is not a file: {file_path}")
        data = path.read_bytes()
        filename = path.name
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    else:
        data = base64.b64decode(image_base64)

    async with get_client() as client:
        r = await client.post(
            f"/api/nodes/{node_id}/upload-asset",
            files={"file": (filename, data, mime_type)},
        )
        raise_for_api_error(r)
        return r.json()


@mcp_server.tool()
async def link_reference_asset(track_id: str, step_index: int, source_node_id: str, source_asset_id: str) -> dict:
    """Place an existing asset in another cell without copying the file --
    creates a reference node pointing at the original."""
    return await _post(
        "/api/nodes",
        {
            "track_id": track_id,
            "step_index": step_index,
            "kind": "asset",
            "node_type": "asset.refasset",
            "inputs": [{"type": "explicit", "node_id": source_node_id, "output_id": source_asset_id}],
        },
    )


@mcp_server.tool()
async def set_prompt(capability_id: str, workflow_node_id: str, input_key: str, value: str) -> dict:
    """Edit the literal prompt text baked into this capability's own ComfyUI
    graph, at (workflow_node_id, input_key) -- get those from list_prompt_fields.

    Use this for BOTH kinds of field list_prompt_fields returns, not just the
    non-param (is_variable: false) ones: a param-mapped field's node.params
    value only overrides this literal when a node instance has actually been
    touched (see set_node_params); a fresh, never-touched instance still runs
    on whatever's sitting here -- confirmed 2026-08-09 by tracing
    resolve_node_inputs/build_workflow, neither of which falls back to
    NodeTemplate.defaults or param_schema's own field default for a text
    field. This is the only thing that changes what a fresh instance of a
    mapped field generates.

    If this capability follows another instance's prompts, the write is
    redirected to its leader -- which is also mirrored into every other
    follower of that leader. The response lists every capability changed, so
    the caller can see it edited more than the one instance it named.
    """
    capability = await _get(f"/api/capabilities/{capability_id}")
    leader_id = (capability.get("config") or {}).get("prompt_leader_id")
    target_id = str(leader_id) if leader_id else capability_id

    updated = await _patch(
        f"/api/capabilities/{target_id}/text-fields",
        {"node_id": workflow_node_id, "input_key": input_key, "value": value},
    )

    siblings = await _get("/api/capabilities")
    affected = [target_id] + [
        str(c["id"]) for c in siblings if (c.get("config") or {}).get("prompt_leader_id") == target_id
    ]
    return {
        "requested_capability_id": capability_id,
        "written_to_capability_id": target_id,
        "redirected_to_leader": bool(leader_id),
        "affected_capability_ids": affected,
        "capability": updated,
    }


@mcp_server.tool()
async def list_prompt_fields(capability_id: str) -> list[dict]:
    """Every prompt-shaped text field worth knowing about for this
    capability's node type, each with the (node_id, input_key) set_prompt
    needs -- the discovery step for it.

    `is_variable` tells you whether the SAME field is also independently
    settable per node instance via set_node_params (true), or only exists in
    the graph (false) -- it does NOT change which tool edits what a fresh
    instance generates; that's always set_prompt, on this same (node_id,
    input_key), either way. See set_prompt's docstring for why. (There is
    deliberately no tool for `PATCH .../variable-default` -- it only writes
    param_schema's own cosmetic `default`, never consulted at generation
    time; see CLAUDE.md's MCP section.)
    """
    return await _get(f"/api/capabilities/{capability_id}/text-fields")


# ---------- sub-dashboards (smart pointers, see api/routes/dashboards.py) ----------
# These were a pure gap, not a design choice: dashboards.py's REST routes have
# existed since sub-dashboards shipped, but nothing in this file ever wrapped
# them, so create_node(node_type="asset.subgraph") could produce a node whose
# subgraph_dashboard_id stays permanently null -- a dead pointer with no nested
# grid behind it, and no MCP path to attach one. Fixed 2026-09-14.
# delete_node allows agents to clean up nodes they created (is_agent_created=True),
# while dashboards and tracks still have no agent delete tool.
async def _resolve_or_create_pointer_cell(node_id: str | None, track_id: str | None, step_index: int | None) -> str:
    """Shared by every tool below that needs a free asset cell to turn into a
    pointer: reuse an existing one (`node_id`) or create a fresh empty one at
    (`track_id`, `step_index`) -- the same call the UI's own "+ asset" button
    makes (kind="asset", no node_type yet) -- so the common case doesn't need
    a separate create_node round trip first."""
    if node_id is not None:
        return node_id
    if track_id is None or step_index is None:
        raise RuntimeError("Pass either node_id, or both track_id and step_index, to name the pointer cell.")
    node = await _post(
        "/api/nodes",
        {
            "track_id": track_id,
            "step_index": step_index,
            "kind": "asset",
        },
    )
    return node["id"]


@mcp_server.tool()
async def create_dashboard(
    track_id: str | None = None,
    step_index: int | None = None,
    name: str = "",
    node_id: str | None = None,
    asset_only_view: bool = False,
) -> dict:
    """Create a brand-new, empty sub-dashboard (its own nested grid) and the
    pointer cell that opens it, in one call.

    Common case: pass `track_id`/`step_index` for a fresh cell there -- no
    need to call create_node first. Pass `node_id` instead to reuse an
    *existing* free asset cell: it must not be a workflow's own materialized
    output and must not already point at a dashboard. Don't upload a picture
    into that cell beforehand either way -- a subgraph node's face is
    Dashboard.result_asset_id (see set_dashboard_result), not whatever asset
    the cell held before it became a pointer; anything uploaded there first
    would just go orphaned.

    `name` is the only place in this app a container gets a name at all --
    individual nodes and tracks have none. Pass the chart/picture name here,
    e.g. "Chart_Gambeson". Set `asset_only_view=True` for an assets-only
    container (gallery collage preview instead of a single result); you can
    also toggle it later with `rename_dashboard`. The response's `id` is the
    new dashboard: pass it as `dashboard_id` to create_track / create_node /
    get_project_recipe to build out its contents (an asset cell for the source
    image, a workflow cell next to it, etc.).
    """
    resolved_node_id = await _resolve_or_create_pointer_cell(node_id, track_id, step_index)
    return await _post(
        "/api/dashboards",
        {"node_id": resolved_node_id, "name": name, "asset_only_view": asset_only_view},
    )


@mcp_server.tool()
async def get_dashboard(dashboard_id: str) -> dict:
    """Read one sub-dashboard: its name, live node/pointer counts, owner node,
    and result_asset_id (the picture every pointer into it shows)."""
    return await _get(f"/api/dashboards/{dashboard_id}")


@mcp_server.tool()
async def set_project_cover(project_id: str, asset_id: str | None = None) -> dict:
    """Set the picture shown on the project's card on the home page.

    asset_id may be any IMAGE asset: one from this or another project, or a
    chat attachment / generation that belongs to no project yet (it is then
    adopted into this project's library). A mesh/STL can't be a cover. Pass
    asset_id=None to clear it, after which the card shows a random project
    image again.
    Returns the project, with preview_asset_id as set."""
    return await _patch(f"/api/projects/{project_id}", {"preview_asset_id": asset_id})


@mcp_server.tool()
async def rename_dashboard(dashboard_id: str, name: str | None = None, asset_only_view: bool | None = None) -> dict:
    """Rename a sub-dashboard and/or toggle its asset-only view. Omit whichever
    of the two you're not changing -- only the ones passed are touched."""
    payload = {k: v for k, v in {"name": name, "asset_only_view": asset_only_view}.items() if v is not None}
    return await _patch(f"/api/dashboards/{dashboard_id}", payload)


@mcp_server.tool()
async def copy_dashboard(
    dashboard_id: str,
    track_id: str | None = None,
    step_index: int | None = None,
    name: str = "",
    node_id: str | None = None,
) -> dict:
    """Copy an existing sub-dashboard's structure and workflow settings into a
    brand-new one, and turn a pointer cell (fresh at track_id/step_index, or
    an existing free one via node_id -- same rules as create_dashboard) into
    that copy's owner.

    Useful for a batch of near-identical charts: build one dashboard fully
    (source image, upscale workflow with the right params, result cell), then
    copy_dashboard it for each of the others instead of re-entering the same
    template/params by hand. What actually copies (core/subgraph_copy.py):
    structure and a workflow node's own settings (template, params, slot refs,
    variants, backend, use_api) -- yes, including the numbers, so identical
    source dimensions mean nothing to re-tune per copy. What does NOT copy:
    any workflow's own materialized output (left as a hole to regenerate), and
    the source *picture* itself -- the copy's asset cell comes across as a
    reference to the same original file, not a new upload, so for a batch
    where every chart is a different picture you still need to point that
    cell at (or upload) the correct image for the new one afterward.
    """
    resolved_node_id = await _resolve_or_create_pointer_cell(node_id, track_id, step_index)
    return await _post(f"/api/dashboards/{dashboard_id}/copy", {"node_id": resolved_node_id, "name": name})


@mcp_server.tool()
async def add_pointer(
    dashboard_id: str,
    track_id: str | None = None,
    step_index: int | None = None,
    node_id: str | None = None,
) -> dict:
    """Point an additional free asset cell (fresh at track_id/step_index, or
    an existing free one via node_id) at an existing sub-dashboard -- a second
    way in to the same nested grid, not a copy of it. Unlike the dashboard's
    owner (the one create_dashboard/copy_dashboard makes), this pointer is a
    non-tree edge and is always safe to leave in place or discard later
    without affecting the dashboard's contents."""
    resolved_node_id = await _resolve_or_create_pointer_cell(node_id, track_id, step_index)
    return await _post(f"/api/dashboards/{dashboard_id}/pointers", {"node_id": resolved_node_id})


@mcp_server.tool()
async def set_dashboard_result(dashboard_id: str, asset_id: str | None = None) -> dict:
    """Choose which asset generated inside this sub-dashboard is its result --
    the face every pointer into it (including the one sitting in the parent
    grid) shows from then on. Pass asset_id=None to clear it back to blank.

    The asset must have been produced inside this dashboard's own grid. A
    reference (asset.refasset) to a picture made elsewhere is refused on
    purpose: a dashboard's face is what that dashboard made. Don't work around
    it by copying the picture in (e.g. a full-frame native.crop) -- if the
    result you want lives somewhere else, flag the cell and leave it for the
    person to decide."""
    return await _post(f"/api/dashboards/{dashboard_id}/result", {"asset_id": asset_id})


@mcp_server.tool()
async def transfer_ownership(dashboard_id: str, node_id: str) -> dict:
    """Hand the main-pointer role to another existing pointer at the same
    dashboard. Rarely needed by an agent -- mainly here for parity with the UI
    -- since create_dashboard already makes its own pointer the owner."""
    return await _post(f"/api/dashboards/{dashboard_id}/transfer-ownership", {"node_id": node_id})


# ---------- running ----------
@mcp_server.tool()
async def run_node(node_id: str, variants: int = 1, backend: str = "comfy", session_mode: str = "interactive",
                   chat_id: str = "", in_current_chat: bool = False) -> dict:
    """Start generating. Returns immediately -- node_id is the handle.

    ALWAYS pass chat_id (the current Agent chat_id from your session
    instructions): you are then messaged in this chat the moment the node is
    done or failed, so do NOT poll with await_node/get_runs_status -- finish
    your turn (or do other work) and wait for that message. Without chat_id
    nothing wakes you and you would have to poll.

    For a native.agent_task node:
    - default (in_current_chat=False) spawns/reuses a separate task chat;
    - in_current_chat=True binds the node to YOUR current chat without spawning
      a child chat or sending a prompt, so you can execute the work yourself and
      call finish_task(task_id=node_id, asset_ids=[...], message="...").

    backend "comfy" is the local GPU (free), "api" is a paid provider. In
    session_mode "auto" (unattended/overnight) a paid run is refused outright
    and the cell is flagged for review instead, so nothing bills while nobody
    is watching. Which GPU actually takes the job is the scheduler's business,
    not the caller's.
    """
    node = await _get(f"/api/nodes/{node_id}")
    if (node.get("node_type") or "").startswith(studio.tripo_nodes.PREFIX):
        return await studio.start_workflow(uuid.UUID(node_id), chat_id, str(uuid.uuid4()), _tripo_chat())
    if in_current_chat:
        if node.get("node_type") != "native.agent_task":
            raise ValueError("in_current_chat is only supported for native.agent_task nodes")
        target_chat = chat_id or _tripo_chat() or ""
        _check_chat_id(target_chat)
        return await _post("/api/agent-tasks/claim", {"node_id": node_id, "chat_id": target_chat})
    use_api = backend == "api" or (node.get("node_type") or "").startswith("native.google_")
    admitted = None
    if session_mode != "auto":
        admitted = await _admit_google(node, chat_id, variants)
    if use_api and session_mode == "auto":
        node = await _get(f"/api/nodes/{node_id}")
        track = await _get(f"/api/tracks/{node['track_id']}")
        await _post(
            "/api/annotations",
            {
                "project_id": track["project_id"],
                "node_ids": [node_id],
                "text": "Skipped in unattended mode: this step needs a paid API backend. Run it by hand.",
                "source": "agent",
            },
        )
        return {
            "blocked": True,
            "node_id": node_id,
            "reason": "paid backend refused in session_mode=auto; cell flagged for manual review",
        }

    if chat_id:
        _check_chat_id(chat_id)
    if node.get("node_type") != "native.agent_task":
        await _patch(
            f"/api/nodes/{node_id}",
            {"requested_variants": variants, "use_api": use_api, "backend_mode": "auto"},
        )
    try:
        run = await _post(f"/api/nodes/{node_id}/generate")
    except Exception:
        if admitted:
            await _release_google([admitted])
        raise
    out = {"blocked": False, "node_id": node_id, "status": run["status"],
           "requested_variants": run["requested_variants"]}
    if run.get("reused_agent_task"):
        out.update(reused_agent_task=True, agent_chat_id=run["agent_chat_id"],
                   agent_chat_status=run["agent_chat_status"], task_updated=run["task_updated"])
    if run["status"] in _TERMINAL:
        return out
    if chat_id:
        if chat_id != out.get("agent_chat_id"):
            node_watch.watch([node_id], chat_id)
            out["subscribed"] = "You will be messaged in this chat when it finishes. Do not poll."
    else:
        out["hint"] = "No chat_id given: nobody will wake you when this finishes. Pass chat_id, or notify_when_done."
    return out


async def _admit_google(node: dict, chat_id: str, variants: int) -> uuid.UUID | None:
    """A paid Google run must fit this chat's approved allowance or get an Allow card."""
    op = (node.get("node_type") or "").removeprefix("native.google_")
    if op not in google_nodes.OPS:
        return None
    chat = _tripo_chat() or chat_id
    _check_chat_id(chat)
    node_id = uuid.UUID(node["id"])
    price = google_nodes.estimate(op, node.get("params") or {})
    await google_budget.admit(chat, [(node_id, price, max(1, variants))], what=op)
    return node_id


async def _release_google(node_ids: list) -> None:
    async with async_session_maker() as db:
        for node_id in node_ids:
            await google_budget.release(db, node_id)
        await db.commit()


@mcp_server.tool()
async def run_nodes_batch(node_ids: list[str], chat_id: str) -> dict:
    """Run several Google image nodes through Google's Batch API: HALF the
    price, but the results take anything from minutes to 24 hours. Use it when
    nobody needs the pictures right away; send all of them in one call. Set up
    each node first (prompt, model, size, references; requested variants). A
    node that needs another one's picture goes in a later call. One Allow card
    or the chat's Google allowance covers the whole call. You are messaged as
    nodes finish -- don't poll."""
    _check_chat_id(chat_id)
    chat = _tripo_chat() or chat_id
    items = []
    for node_id in dict.fromkeys(node_ids):
        node = await _get(f"/api/nodes/{node_id}")
        if node.get("node_type") != "native.google_image":
            raise ValueError(f"{node_id}: only Google image nodes can be batched")
        price = google_nodes.estimate("image", {**(node.get("params") or {}), "batch": True})
        items.append((uuid.UUID(node_id), price, max(1, node.get("requested_variants") or 1)))
    await google_budget.admit(chat, items, what=f"Batch, {len(items)} nodes")
    try:
        out = await _post("/api/google/batch", {"node_ids": [str(n) for n, _, _ in items], "chat_id": chat})
    except Exception:
        await _release_google([n for n, _, _ in items])
        raise
    node_watch.watch([str(n) for n, _, _ in items], chat_id)
    return out


@mcp_server.tool()
async def google_chat_budget(chat_id: str, total_limit_usd: float | None = None) -> dict:
    """Read this chat's Google allowance. When the person names a sum they allow
    ("no more than $5 of Google"), set it once: they confirm on an Allow card.
    It is cumulative and zero disables it. Runs inside it need no card (up to 5%
    over is fine); without a limit, or above it, every run asks. A limit is
    permission for requested work, not a request to generate."""
    authenticated = _tripo_chat()
    studio.check_chat(chat_id, authenticated)
    if total_limit_usd is None:
        return await google_budget.status(chat_id)
    if total_limit_usd and not authenticated:
        raise ValueError("A chat-bound MCP connection is required to set a budget")
    return await google_budget.set_limit(chat_id, total_limit_usd)


@mcp_server.tool()
async def notify_when_done(node_ids: list[str], chat_id: str) -> dict:
    """Subscribe this chat to nodes already running: when each is done or
    failed you get a message here, instead of polling. Use the current Agent
    chat_id from your session instructions."""
    _check_chat_id(chat_id)
    node_watch.watch(node_ids, chat_id)
    return {"subscribed": node_ids}


def _check_chat_id(chat_id: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id):
        raise ValueError("Use the current Agent chat_id or session UUID from your session instructions")


@mcp_server.tool()
async def await_node(node_id: str, timeout_seconds: int = 300) -> dict:
    """Prefer run_node(chat_id=...) -- it messages you when the node finishes,
    which costs nothing. Use this only for a short, one-off wait.

    Wait for a node to finish, up to timeout_seconds. Always returns -- on
    timeout it reports the last status seen rather than blocking forever.

    Reads status straight from the database rather than through the HTTP API:
    this is the one polling loop in the tool set, and a nested request per poll
    would hold a connection from the same pool the workers are using.
    """
    poll_interval = max(2.0, min(10.0, timeout_seconds / 20))
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    node_uuid = uuid.UUID(node_id)

    while True:
        async with async_session_maker() as db:
            node = await db.get(Node, node_uuid)
            if node is None:
                raise RuntimeError(f"Node {node_id} not found")
            status = node.status.value if hasattr(node.status, "value") else str(node.status)
            error = node.error
        if status in _TERMINAL:
            return {"node_id": node_id, "status": status, "error": error, "timed_out": False}
        if asyncio.get_running_loop().time() >= deadline:
            return {"node_id": node_id, "status": status, "error": error, "timed_out": True}
        await asyncio.sleep(poll_interval)


@mcp_server.tool()
async def get_runs_status(node_ids: list[str]) -> list[dict]:
    """Non-blocking status check for several nodes at once. Don't loop on it:
    subscribe with run_node(chat_id=...) or notify_when_done instead."""
    out = []
    for node_id in node_ids:
        node = await _get(f"/api/nodes/{node_id}")
        out.append(
            {
                "node_id": node_id,
                "status": node["status"],
                "error": node.get("error"),
                "requested_variants": node.get("requested_variants"),
            }
        )
    return out


@mcp_server.tool()
async def rerun_node(node_id: str, chat_id: str = "") -> dict:
    """Re-roll a failed or orphaned node: discards the old attempt and its
    outputs, then queues a fresh one with the same inputs and params.

    Agent tasks can survive a server restart in their existing chat. If that
    chat is active or scheduled to resume after a quota reset, wait for it.
    """
    node = await _get(f"/api/nodes/{node_id}")
    admitted = await _admit_google(node, chat_id, node.get("requested_variants") or 1)
    try:
        new = await _post(f"/api/nodes/{node_id}/reroll")
    except Exception:
        if admitted:
            await _release_google([admitted])
        raise
    if admitted:
        async with async_session_maker() as db:
            await google_budget.move(db, admitted, uuid.UUID(new["id"]))
            await db.commit()
    return new


@mcp_server.tool()
async def cancel_node(node_id: str) -> dict:
    """Stop a node's generation: every variant still queued, waiting for a
    backend or running is cancelled. Variants that already finished are kept,
    and the node settles as done on them -- the way out when some variants
    came back and the rest are stuck. Takes a moment to land; confirm with
    get_runs_status."""
    jobs = await _get(f"/api/nodes/{node_id}/jobs")
    live = [j for j in jobs if j["status"] in ("pending", "running", "waiting_for_backend")]
    await _post(f"/api/nodes/{node_id}/cancel")
    return {
        "node_id": node_id,
        "cancelled_variants": [j["variant_index"] for j in live],
        "kept_variants": [j["variant_index"] for j in jobs if j["status"] == "done"],
    }


# ---------- candidates ----------
# Claude looks at no more than ~1568 px on the long edge; anything bigger is
# downscaled on arrival anyway, so sending it only costs transfer. The originals
# are the problem this exists for: an 8K upscale is tens of MB, and returning
# one as is closed the MCP connection outright (2026-09-27).
_VIEW_MAX_PX = 1568


def _agent_view(data: bytes, max_px: int, region: list[float] | None) -> tuple[bytes, str, tuple[int, int]]:
    """An image as the agent should see it: `region` (fractions of the
    original) cut out first, then scaled to fit max_px. Returns the bytes,
    their format and the size actually sent. Blocking -- decoding an 8K PNG
    takes about a second and ~130 MB, so callers run it in a thread."""
    with PILImage.open(io.BytesIO(data)) as img:
        if region is None and not (max_px and max(img.size) > max_px):
            return data, (img.format or "png").lower(), img.size
        # Real transparency is kept (native.mask bakes its holes into alpha), so
        # that goes out as PNG; everything else as JPEG, several times smaller.
        alpha = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
        view = img
        if region is not None:
            view = video_info.crop_region(img, region)
        if view.mode not in ("RGB", "RGBA"):
            view = view.convert("RGBA" if alpha else "RGB")
        if max_px and max(view.size) > max_px:
            view.thumbnail((max_px, max_px), PILImage.LANCZOS)
        buf = io.BytesIO()
        if alpha and view.getchannel("A").getextrema()[0] < 255:
            view.save(buf, "PNG")
            return buf.getvalue(), "png", view.size
        view.convert("RGB").save(buf, "JPEG", quality=90)
        return buf.getvalue(), "jpeg", view.size


async def _render_asset_for_agent(
    asset_id: str,
    kind: str,
    mime_type: str,
    storage_key: str,
    *,
    max_px: int,
    region: list[float] | None,
    start_sec: float | None = None,
    end_sec: float | None = None,
    frames: int | None = None,
    separate: bool = False,
    include_video_hint: bool = True,
) -> list:
    """Render an asset (image/mask, video contact sheet or frames, or mesh
    four-view contact sheet) into MCP text + Image content blocks."""
    from mcp.server.fastmcp import Image

    video_info.validate_region(region)
    has_video_opts = any((start_sec is not None, end_sec is not None, frames is not None, separate))
    if kind != "video" and has_video_opts:
        raise ValueError("start_sec, end_sec, frames and separate only apply to video assets")

    if kind == "video":
        async with _decode_semaphore:
            data = await asyncio.to_thread(get_storage().get_object, storage_key)
            result = await asyncio.to_thread(
                video_info.inspect_video,
                data,
                max_px=max_px,
                region=region,
                start_sec=start_sec,
                end_sec=end_sec,
                frames=frames,
                separate=separate,
            )
        summary = video_info.format_video_summary(
            asset_id, result, region, include_hint=include_video_hint
        )
        if result["mode"] == "sheet":
            return [summary, Image(data=result["data"], format=result["format"])]
        dur = result["meta"].get("duration_sec") or 0.0
        blocks: list = [summary]
        for frame_item in result["frames"]:
            if len(result["frames"]) > 1:
                lbl = video_info._format_ts(frame_item["time_sec"], dur, frame_item["index"])
                w, h = frame_item["size"]
                blocks.append(f"frame {lbl} ({w}x{h})")
            blocks.append(Image(data=frame_item["data"], format=frame_item["format"]))
        return blocks

    if kind == "mesh":
        # A quick look without Blender: four views (front/side/top/three-quarter)
        # of the shape, and the facts. scene_create is for working on it.
        from app.core import mesh_info

        data = await asyncio.to_thread(get_storage().get_object, storage_key)
        try:
            facts = await asyncio.to_thread(mesh_info.describe, data)
            sheet = await asyncio.to_thread(mesh_info.contact_sheet, data)
        except ValueError as exc:
            return [
                f"asset {asset_id} is a mesh ({mime_type}) that can't be previewed here: {exc}; "
                "open it with scene_create to look at it"
            ]
        return [
            f"asset {asset_id} (mesh, {facts['format']}): front / side / top / three-quarter views, "
            f"{facts['triangles']:,} triangles, size {facts['bounding_box_size']}. {facts['axes']}. "
            "A quick look at the shape, not a render; scene_create + scene_render for detail.",
            Image(data=sheet, format="png"),
        ]

    if kind not in ("image", "mask"):
        return [f"asset {asset_id} is a {kind} ({mime_type}), which can't be shown as a picture"]

    data = await asyncio.to_thread(get_storage().get_object, storage_key)
    view, fmt, size = await asyncio.to_thread(_agent_view, data, max_px, region)
    shown = "region " + str(region) + ", " if region else ""
    return [f"asset {asset_id} ({kind}, {shown}sent at {size[0]}x{size[1]})", Image(data=view, format=fmt)]


@mcp_server.tool()
async def get_candidates(
    node_id: str, max_images: int = 8, max_px: int = _VIEW_MAX_PX, region: list[float] | None = None
) -> list:
    """Look at a node's outputs directly, so they can be judged rather than
    guessed at from metadata. Images and masks come back as pictures, videos
    as timestamped contact sheets (with duration/fps/resolution/audio facts),
    and meshes (GLB/STL) as four-view contact sheets.

    The first line lists every output -- asset_id, kind, whether it's selected,
    its full size, and duration/fps for videos -- whatever max_images is, so
    max_images=0 is the cheap way to get just the ids (for select_candidate or
    set_dashboard_result).

    Visuals come back scaled to fit max_px on the long edge; about 1568 is the
    most a model actually looks at. To inspect detail -- seams between upscale
    tiles, lettering, a hand -- pass region=[left, top, right, bottom] as
    fractions of the image (e.g. [0.4, 0.4, 0.6, 0.6] for the middle): the crop
    is cut from the full-size original before scaling, so a small enough
    region shows real pixels. For a video time range or individual full-size
    frames, call view_asset(asset_id, start_sec=..., end_sec=..., frames=...,
    separate=True). max_px=0 sends images unscaled -- avoid it on anything big.
    """
    video_info.validate_region(region)

    outputs = await _get(f"/api/nodes/{node_id}/outputs")
    listing = []
    for asset in outputs:
        entry = {
            "asset_id": asset["id"],
            "name": asset.get("name"),
            "kind": asset.get("kind"),
            "selected": asset.get("selected"),
            "size": f"{asset['width']}x{asset['height']}" if asset.get("width") else None,
            "mime_type": asset.get("mime_type"),
            "created_at": asset.get("created_at"),
        }
        if asset.get("duration_ms") is not None:
            entry["duration_ms"] = asset["duration_ms"]
        if asset.get("fps") is not None:
            entry["fps"] = asset["fps"]
        listing.append(entry)
    content: list = [{"type": "text", "text": f"{len(outputs)} candidate(s) for node {node_id}: {listing}"}]

    for asset in outputs[: max(0, max_images)]:
        mime_type = asset.get("mime_type") or ""
        kind = asset.get("kind") or ("video" if mime_type.startswith("video/") else "image")
        try:
            blocks = await _render_asset_for_agent(
                asset["id"],
                kind,
                mime_type,
                asset["storage_key"],
                max_px=max_px,
                region=region,
                include_video_hint=True,
            )
        except Exception as exc:  # one unreadable output shouldn't cost the agent the rest
            content.append({"type": "text", "text": f"asset {asset['id']}: can't show it ({exc!r})"})
            continue
        content.extend(blocks)
    return content


@mcp_server.tool()
async def show_in_chat(chat_id: str, asset_id: str, caption: str = "") -> dict:
    """Show an existing Orchestrator asset to the person in the Agent chat.

    Works for Claude, Codex and Antigravity, in project or Dev chats. Use the
    current chat_id from your session instructions. Find the asset_id through
    get_project_recipe, get_candidates, get_board/list_board_items, etc.
    Images appear as previews, audio/video as players, other formats as file
    downloads. This publishes to the PERSON's chat; get_candidates instead
    gives images to YOU for inspection. No base64 or public URL is needed.
    Does not generate, upload, move, delete or modify the original asset.
    """
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id):
        raise ValueError("Use the current Agent chat_id or session UUID from your session instructions")
    return await _post(f"/api/agent-chats/{chat_id}/media", {"asset_id": asset_id, "caption": caption})


@mcp_server.tool()
async def name_asset(asset_id: str, name: str = "", from_container: bool = False) -> dict:
    """Give an unnamed asset a name (no extension -- the download adds it).

    The name is what the file downloads as, unless the asset is a dashboard's
    marked result (then the dashboard's name wins, and naming it is refused --
    use rename_dashboard). Generated assets start unnamed; uploads start with
    the uploaded file's name. You may only name an asset whose name is empty
    (see `name` in get_candidates / list_reference_assets); renaming one that
    already has a name is the person's call, so it's refused.

    from_container=True ignores `name` and names it after the sub-dashboard
    its cell sits in, numbered unique there ("Knight armour 2", "... 3").
    """
    if from_container:
        name = (await _get(f"/api/assets/{asset_id}/container-name"))["name"]
        if not name:
            raise ValueError("This asset's cell isn't in a named sub-dashboard, so there is no container name to take")
    return await _patch(f"/api/assets/{asset_id}/name", {"name": name})


@mcp_server.tool()
async def select_candidate(node_id: str, kept_asset_id: str) -> dict:
    """Settle one candidate as the chosen image for its cell.

    Nothing is destroyed: the kept image takes over the original cell and any
    remaining candidates move to their own branch, so a different choice can
    still be made later by hand.

    The leftovers move, so the picker's own id is no longer what sits in the
    original cell -- both are reported back.
    """
    async with async_session_maker() as db:
        picker = await db.get(Node, uuid.UUID(node_id))
        if picker is None:
            raise RuntimeError(f"Node {node_id} not found")
        origin_track_id, origin_step = picker.track_id, picker.step_index

    await _post(f"/api/nodes/{node_id}/pick-candidate", {"kept_asset_id": kept_asset_id})

    async with async_session_maker() as db:
        result = await db.execute(
            select(Node).where(
                Node.track_id == origin_track_id,
                Node.step_index == origin_step,
                Node.status != "discarded",
            )
        )
        settled = result.scalars().first()
        picker = await db.get(Node, uuid.UUID(node_id))
        leftovers = 0
        if picker is not None:
            count = await db.execute(select(Asset).where(Asset.node_id == picker.id))
            leftovers = len(list(count.scalars().all()))

    return {
        "settled_node_id": str(settled.id) if settled else None,
        "settled_node_type": settled.node_type if settled else None,
        "picker_node_id": node_id,
        "picker_moved": bool(picker and picker.track_id != origin_track_id),
        "remaining_candidates": leftovers,
    }


# ---------- review ----------
# A cell's comments are one thread (one per set of cells), shared with the
# person: flag_cell starts it or continues it, reply_to_flag answers in it,
# resolve_flag marks it done. What anyone said is never removed from here --
# there is deliberately no delete tool, the same way there is none for nodes:
# closing a thread is how an agent says "handled", and cleaning up stays a
# person's call.
@mcp_server.tool()
async def flag_cell(node_id: str, note: str) -> dict:
    """Leave a note on a cell for the person to read, and carry on.

    Use this instead of stopping to ask a question when running unattended.
    It shows up as a comment frame on the grid, the same thread a person
    writes in by hand. If the cell already has a thread this continues it
    (and reopens it if it was resolved) rather than stacking a second frame
    on the same cell -- so for a status update on work you announced earlier,
    prefer reply_to_flag on that thread, or edit_flag_message if you'd rather
    update your earlier message in place.
    """
    node = await _get(f"/api/nodes/{node_id}")
    track = await _get(f"/api/tracks/{node['track_id']}")
    return await _post(
        "/api/annotations",
        {"project_id": track["project_id"], "node_ids": [node_id], "text": note, "source": "agent"},
    )


@mcp_server.tool()
async def list_flags(project_id: str, include_resolved: bool = False) -> list[dict]:
    """Comment threads on a project's grid, each with every message in it,
    oldest first, and `source` saying who wrote it ("user" is the person,
    "agent" is you or another agent).

    Read the last message to see where a thread stands: one ending in a
    "user" message is the person talking to you -- an instruction, feedback
    on something you made -- and is yours to act on, then answer with
    reply_to_flag. Resolved threads are left out unless include_resolved; a
    new message in one reopens it, so anything the person comes back to
    shows up here again by itself.
    """
    threads = await _get(f"/api/projects/{project_id}/annotations")
    return threads if include_resolved else [t for t in threads if not t["resolved"]]


@mcp_server.tool()
async def reply_to_flag(flag_id: str, text: str, resolve: bool = False) -> dict:
    """Answer in a comment thread (flag_id is the thread's id from list_flags
    or flag_cell).

    resolve=True also marks the thread done in the same call -- the usual way
    to report back on something the person asked for ("done: ..., have a
    look"). A resolved thread stays on the grid, just quieter, and reopens if
    anyone writes in it again.
    """
    thread = await _post(f"/api/annotations/{flag_id}/messages", {"text": text, "source": "agent"})
    if resolve:
        thread = await _patch(f"/api/annotations/{flag_id}", {"resolved": True, "source": "agent"})
    return thread


@mcp_server.tool()
async def resolve_flag(flag_id: str, resolved: bool = True) -> dict:
    """Mark a comment thread done without writing anything, or reopen it
    (resolved=False). Nothing in it is deleted either way."""
    return await _patch(f"/api/annotations/{flag_id}", {"resolved": resolved, "source": "agent"})


@mcp_server.tool()
async def edit_flag_message(message_id: str, text: str) -> dict:
    """Rewrite one of your own messages in a thread -- e.g. turn an earlier
    "in progress, don't touch" into "done". Only messages you wrote
    (source="agent") can be edited; a person's message is theirs, so answer
    it with reply_to_flag instead."""
    return await _patch(f"/api/annotation-messages/{message_id}", {"text": text, "source": "agent"})


# ---------- backends ----------
@mcp_server.tool()
async def list_backends() -> list[dict]:
    """Configured backends (GPU instances and paid API providers), with their
    ids -- needed to turn a machine you know by address into an id."""
    return await _get("/api/backends")


# ---------- authoring ----------
@mcp_server.tool()
async def create_node_type(
    workflow_json: dict,
    name: str,
    node_type_slug: str,
    backend_id: str,
    param_mapping: dict,
) -> dict:
    """Register a ComfyUI workflow as a new node type, bound to one backend.

    `param_mapping` maps a field name to the workflow input it fills:
    `{"seed": {"node_id": "3", "input_key": "seed"}, ...}`. It is required, and
    must include `seed` -- without a seed to vary, asking for several variants
    would produce the same image several times.

    A LoadImage node's own "image" input can be named here too -- e.g.
    `"pose_reference": {"node_id": "151", "input_key": "image"}` -- which is
    the only way to tell two image roles apart on a workflow with more than
    one LoadImage node; each entry's own `"label"` (falls back to that
    LoadImage's ComfyUI title) becomes the field's label. Any LoadImage left
    unnamed still gets an auto-numbered field of its own, so mapping images
    at all is optional, but every LoadImage in the workflow ends up with
    exactly one image field either way.

    Add `"optional": true` to an image entry (e.g. a growable reference-image
    node like Qwen Image 2.1's, which takes images.image_1..image_16) to let
    that slot be left empty per node instance -- it still reserves its row on
    the grid (row-span is fixed per node type, not per instance), but an
    unfilled optional slot's LoadImage node is pruned from the graph at run
    time instead of submitting whatever placeholder the workflow was captured
    with. Only settable this way; an auto-numbered (unnamed) image field is
    always required.

    The workflow is checked against the mapping first; on any mismatch nothing
    is created at all, and the error names what's available.
    """
    return await _post(
        "/api/node-types",
        {
            "workflow_json": workflow_json,
            "name": name,
            "node_type_slug": node_type_slug,
            "backend_id": backend_id,
            "param_mapping": param_mapping,
        },
    )


@mcp_server.tool()
async def capability_exists(node_type_slug: str, backend_id: str) -> dict:
    """Check whether a node type can actually run on a given backend.

    Worth checking before running a node on a specific machine: a node type can
    exist while having no binding for that machine, in which case the job never
    progresses and nothing says why.
    """
    return await _get(f"/api/node-types/{node_type_slug}/capability-exists", backend_id=backend_id)


@mcp_server.tool()
async def get_capability_workflow(node_type_slug: str, exclude_backend_id: str | None = None) -> dict:
    """Fetch a working version of this node type from another backend, to adapt
    for one that lacks it -- the recipe that already works elsewhere."""
    params = {"exclude_backend_id": exclude_backend_id} if exclude_backend_id else {}
    return await _get(f"/api/node-types/{node_type_slug}/reference-capability", **params)


@mcp_server.tool()
async def add_capability(node_type_slug: str, backend_id: str, workflow_json: dict, param_mapping: dict) -> dict:
    """Make an existing node type runnable on another backend, using a workflow
    adapted to whatever models that machine actually has.

    Validated like create_node_type, plus one more rule: the workflow must take
    the same number of images as the node type already declares, since that
    count sets how many rows the node covers on the grid for every backend.
    """
    return await _post(
        f"/api/node-types/{node_type_slug}/capabilities",
        {"backend_id": backend_id, "workflow_json": workflow_json, "param_mapping": param_mapping},
    )


# ---------- design doc ----------
@mcp_server.tool()
async def get_design_doc(project_id: str, lang: str = "uk") -> dict:
    """The project's design doc in one language (`lang`: "uk" or "en" -- the
    project has one doc per language, kept separately, not auto-translated):
    its markdown text plus what each reference in it currently resolves to
    (`refs`, keyed by the reference).

    References are ordinary markdown links/images with a scheme instead of a
    URL: `![caption](node:<node id>)` embeds a grid cell as whatever picture it
    stands for now, `![caption](dashboard:<dashboard id>)` a sub-dashboard's
    current result (follows it when a new result is chosen inside),
    `[text](board:<board item id>)` links a sticker, and `asset:<asset id>`
    pins one fixed file.

    A long doc can exceed what one tool result carries; to read one to answer
    a question, use get_design_doc_outline + get_design_doc_section instead."""
    return await _get(f"/api/projects/{project_id}/design-doc", lang=lang)


async def _doc_text(project_id: str | None, doc_id: str | None, lang: str) -> dict:
    if bool(project_id) == bool(doc_id):
        raise ValueError("Pass exactly one of project_id (the project's own doc) or doc_id (a global doc)")
    if project_id:
        return await _get(f"/api/projects/{project_id}/design-doc", lang=lang)
    return await _get(f"/api/design-docs/{doc_id}/text", lang=lang)


@mcp_server.tool()
async def get_design_doc_outline(project_id: str | None = None, doc_id: str | None = None, lang: str = "uk") -> dict:
    """The heading tree of a design doc -- a project's own (`project_id`) or a
    global one (`doc_id`) -- with each section's `id`, `level`, `title` and
    size in `chars`. Read-only; the way into a doc too long to fetch whole:
    look here, then get_design_doc_section by id for the parts you need."""
    return markdown_sections.outline((await _doc_text(project_id, doc_id, lang)).get("content") or "")


@mcp_server.tool()
async def get_design_doc_section(
    section_id: int | None = None,
    project_id: str | None = None,
    doc_id: str | None = None,
    lang: str = "uk",
    part: int = 1,
) -> dict:
    """One section of a design doc by its id from get_design_doc_outline
    (with all its subsections), plus the resolved `refs` that occur in it.
    `section_id` omitted = the text before the first heading.

    A section over ~30k characters doesn't come whole: if it has subsections
    you get its intro and a `subsections` list to read by id; if not, it
    comes in `parts` -- ask again with `part=2`, ... `complete` says whether
    you have all of it. Read-only."""
    doc = await _doc_text(project_id, doc_id, lang)
    result = markdown_sections.section(doc.get("content") or "", section_id, part)
    refs = doc.get("refs") or {}
    result["refs"] = {r: refs[r] for r in dict.fromkeys(REF_PATTERN.findall(result["content"])) if r in refs}
    return result


@mcp_server.tool()
async def set_design_doc(project_id: str, content: str, lang: str = "uk") -> dict:
    """Replace the project's design doc in `lang` ("uk"/"en") with `content`
    (the whole markdown text -- read it with get_design_doc first and edit,
    don't overwrite blind: it's the person's document). Changing one language
    doesn't touch the other; keep them in step yourself if that's the task.
    See get_design_doc for reference syntax."""
    return await _put(f"/api/projects/{project_id}/design-doc?lang={lang}", {"content": content})


@mcp_server.tool()
async def list_global_design_docs() -> list[dict]:
    """Design docs that belong to a folder rather than a project -- e.g. a
    world's lore that several projects draw on. `category_id` is the folder
    (null = top level). Read/write them with get_global_design_doc /
    set_global_design_doc; a project's own doc is get_design_doc."""
    return await _get("/api/design-docs")


@mcp_server.tool()
async def get_global_design_doc(doc_id: str, lang: str = "uk") -> dict:
    """One language ("uk"/"en") of a global design doc, with its references
    resolved -- same shape and reference syntax as get_design_doc."""
    return await _get(f"/api/design-docs/{doc_id}/text", lang=lang)


@mcp_server.tool()
async def set_global_design_doc(doc_id: str, content: str, lang: str = "uk") -> dict:
    """Replace one language of a global design doc with `content`. Same rules
    as set_design_doc: read first, edit, don't overwrite blind."""
    return await _put(f"/api/design-docs/{doc_id}/text?lang={lang}", {"content": content})


# ---------- idea board (roadmap.md §1) ----------
# The point of exposing the board to the agent is that an idea has somewhere to
# land other than a chat that disappears: "propose eight directions for this
# character" becomes eight stickers the user can see, circle and pick from.
@mcp_server.tool()
async def get_board(project_id: str) -> dict:
    """The project's idea board (created on first access). Pre-production lives
    here -- the brief, the references, the divergence -- because the grid is
    convergent by construction and can't hold any of it."""
    return await _get(f"/api/projects/{project_id}/board")


@mcp_server.tool()
async def list_board_items(board_id: str) -> list[dict]:
    """Everything on a board: text stickers, media, circles, freehand strokes,
    connectors and comments. Each item carries its own x/y -- unlike the grid,
    position here is stored, not derived."""
    return await _get(f"/api/boards/{board_id}/items")


@mcp_server.tool()
async def create_note(board_id: str, text: str, x: float = 0, y: float = 0, tag: str | None = None, color: str | None = None) -> dict:
    """Put a text sticker (markdown) on the board.

    `tag` makes it referencable from a node's prompt as `{tag}`, resolved at run
    time. Tags are unique per project; reusing one is rejected rather than left
    ambiguous. Leave it unset for a sticker that's just a thought.

    Stickers you create are marked source="agent" so the user can tell at a
    glance which ideas came from where.
    """
    payload: dict = {"kind": "text", "text": text, "x": x, "y": y, "source": "agent"}
    if tag:
        payload["tag"] = tag
    if color:
        payload["color"] = color
    return await _post(f"/api/boards/{board_id}/items", payload)


@mcp_server.tool()
async def comment_on_board_item(board_id: str, item_id: str, text: str) -> dict:
    """Leave a remark about one sticker -- the board's equivalent of flag_cell."""
    return await _post(
        f"/api/boards/{board_id}/items",
        {"kind": "comment", "target_item_id": item_id, "text": text, "source": "agent"},
    )


@mcp_server.tool()
async def connect_board_items(board_id: str, source_item_id: str, target_item_id: str) -> dict:
    """Draw an arrow between two stickers. Anchored to the items themselves, so
    it follows them when they're moved."""
    return await _post(
        f"/api/boards/{board_id}/items",
        {"kind": "connector", "source_item_id": source_item_id, "target_item_id": target_item_id, "source": "agent"},
    )


@mcp_server.tool()
async def update_board_item(item_id: str, text: str | None = None, x: float | None = None, y: float | None = None) -> dict:
    """Edit a sticker's text or move it."""
    payload = {k: v for k, v in {"text": text, "x": x, "y": y}.items() if v is not None}
    return await _patch(f"/api/board-items/{item_id}", payload)


@mcp_server.tool()
async def delete_board_item(item_id: str) -> dict:
    """Remove a sticker. Its connectors and comments go with it."""
    await _delete(f"/api/board-items/{item_id}")
    return {"deleted": item_id}


@mcp_server.tool()
async def list_reference_assets(project_id: str, tag: str | None = None) -> list[dict]:
    """The project's reference library -- images the board owns, which no grid
    cell does. Place one in a cell with place_reference_asset."""
    return await _get(f"/api/projects/{project_id}/assets", **({"tag": tag} if tag else {}))


@mcp_server.tool()
async def place_reference_asset(track_id: str, step_index: int, asset_id: str) -> dict:
    """Put a library image into a grid cell as a reference node.

    A reference, never a copy and never an owned asset: assets owned by a cell
    are destroyed when that cell is deleted, which would take the picture off
    the board with it. The grid references the library; the board owns it.
    """
    return await _post(
        "/api/nodes",
        {
            "track_id": track_id,
            "step_index": step_index,
            "kind": "asset",
            "node_type": "asset.refasset",
            "inputs": [{"type": "explicit", "output_id": asset_id}],
        },
    )


# ---------- agent tasks (core/agent_task.py) ----------
@mcp_server.tool()
async def view_asset(
    asset_id: str,
    max_px: int = _VIEW_MAX_PX,
    region: list[float] | None = None,
    start_sec: float | None = None,
    end_sec: float | None = None,
    frames: int | None = None,
    separate: bool = False,
) -> list:
    """Look at an asset by its asset_id -- for an asset you were handed that
    isn't in one of your nodes (get_candidates takes a node id), or to zoom in
    on a specific moment/region of a video.

    - Images and masks: scaled to fit max_px; region=[left, top, right, bottom]
      as fractions crops a detail from the original first.
    - Videos (mp4, webm, etc.): returns stream metadata plus a timestamped
      contact sheet (default 12 frames across the whole clip). Pass
      start_sec/end_sec to inspect a time window, frames=N (1..24 for a sheet,
      1..8 when separate=True) to control density, frames=1 for a single frame
      at start_sec (or midpoint of start_sec..end_sec), separate=True to get
      each frame as its own image, and/or region=[left, top, right, bottom]
      to crop a detail (e.g. feet, hands, prop) across all sampled frames.
    - Meshes (GLB/STL): four-view contact sheet plus facts; describe_mesh gives
      the facts alone.
    - Audio/other: can't be shown as a picture.
    """
    video_info.validate_region(region)
    try:
        key = uuid.UUID(asset_id)
    except ValueError:
        raise ValueError(f"{asset_id!r} is not an asset id") from None
    async with async_session_maker() as db:
        asset = await db.get(Asset, key)
    if asset is None:
        raise ValueError(f"no asset {asset_id}")
    kind = getattr(asset.kind, "value", asset.kind)
    return await _render_asset_for_agent(
        asset_id,
        kind,
        asset.mime_type,
        asset.storage_key,
        max_px=max_px,
        region=region,
        start_sec=start_sec,
        end_sec=end_sec,
        frames=frames,
        separate=separate,
        include_video_hint=(not separate and start_sec is None and end_sec is None and frames is None),
    )


@mcp_server.tool()
async def describe_mesh(asset_id: str) -> dict:
    """What a 3D asset (GLB or STL) contains, without opening Blender: format,
    triangle/vertex counts, bounding box size, and for a GLB its materials,
    textures, animations and skins. The axes/unit convention of the format is
    included -- an STL stores no unit. view_asset shows the shape."""
    from app.core import mesh_info

    try:
        key = uuid.UUID(asset_id)
    except ValueError:
        raise ValueError(f"{asset_id!r} is not an asset id") from None
    async with async_session_maker() as db:
        asset = await db.get(Asset, key)
    if asset is None:
        raise ValueError(f"no asset {asset_id}")
    kind = getattr(asset.kind, "value", asset.kind)
    if kind != "mesh":
        raise ValueError(f"asset {asset_id} is a {kind}, not a mesh")
    data = await asyncio.to_thread(get_storage().get_object, asset.storage_key)
    return await asyncio.to_thread(mesh_info.describe, data)


@mcp_server.tool()
async def finish_task(task_id: str, asset_ids: list[str], message: str = "") -> dict:
    """Hand in the result of a TASK you were given (your first message names the
    task_id, or pass the native.agent_task node's own node_id). The assets you
    pass become the task node's output -- one asset per distinct result; several
    means the person chooses between them. With asset_ids=[] it reports that you
    could not complete the task: put the reason in `message`.

    Also works when:
    - the task was claimed with run_node(..., in_current_chat=True);
    - the task node already failed with an error (clears the error);
    - the task node is already done and the person asked for revisions (pass
      non-empty asset_ids to replace the node's output without restarting it)."""
    return await _post(f"/api/agent-tasks/{task_id}/result", {"asset_ids": asset_ids, "message": message})


# ---------- live Blender scenes (core/blender_scene.py) ----------
# A scene is a workshop, not a deliverable: open one over some assets, work in
# it as long as needed, take a result out as an ordinary asset, destroy it.
@mcp_server.tool()
async def scene_help() -> str:
    """The reference for working in a Blender scene: the predefined helpers
    (render_to, set_view, verts_under_mask, grow, falloff, ...), the rules that
    matter (render resolution before framing, a mask only reaches the
    camera-facing surface, look at a render after every real change) and a
    worked example. Read it once before the first scene_run."""
    return (await _get("/api/scenes/guide"))["guide"]


@mcp_server.tool()
async def scene_create(asset_ids: list[str], name: str = "", max_tris: int | None = None) -> dict:
    """Open a live Blender scene over existing assets (a mesh to work on, plus
    optionally reference images or a painted mask -- every asset is written to a
    file listed in INPUTS inside the scene). Meshes (GLB/FBX/OBJ) are imported
    automatically. Returns the scene's id and a summary; call scene_help for how to
    work in it.

    A model denser than ~1M triangles is simplified to ~300k first so it fits
    the server's memory -- the input's `note` in the reply says when that
    happened, and the original asset is never changed (what you export is
    therefore the working-detail version). max_tris=0 turns simplification off;
    N simplifies anything over N triangles.

    Only a couple of scenes can be open at once; scene_destroy yours when done.
    An abandoned scene closes itself after ~15 minutes (its checkpoint is kept
    for a week and any call reopens it)."""
    return await _post("/api/scenes", {"asset_ids": asset_ids, "name": name or None, "max_tris": max_tris})


@mcp_server.tool()
async def scene_run(scene_id: str, code: str, timeout_s: float = 120) -> dict:
    """Run Python (bpy) in the scene, in a namespace that persists between
    calls. Returns {ok, output, ms}; on an error `output` is the traceback and
    the scene keeps whatever changed before it. A call longer than timeout_s
    (max 900) is killed and the scene returns to its previous checkpoint.

    The reply may carry `recycled`: the scene process had grown large and was
    restarted from its checkpoint -- the scene is intact but python variables
    from earlier calls are gone. See scene_help."""
    return await _post(f"/api/scenes/{scene_id}/run", {"code": code, "timeout_s": timeout_s})


@mcp_server.tool()
async def scene_render(
    scene_id: str,
    views: list[str] | None = None,
    frames: list[int] | None = None,
    engine: str = "workbench",
    size: int = 512,
    max_px: int = _VIEW_MAX_PX,
    focus: str | None = None,
) -> list:
    """LOOK at the scene: renders it and returns the picture so you can judge
    your work instead of trusting numbers. Do this after every real change.

    views: front back left right top bottom three_quarter three_quarter_back
    (default ["front"]); give several for a contact sheet, each tile labelled.
    frames: animation frames to render (a row per frame) -- for checking an
    animation. engine: workbench (instant, default) | eevee (nicer) | cycles
    (slow). size: pixels per tile.

    focus: a bone name -- close up on that bone and everything under it (a hand
    with its fingers) instead of the whole model, re-aimed on every frame so it
    follows the motion. With a hand as focus, views may also be palm, back_of_hand,
    thumb_side, pinky_side, fingertips, wrist: relative to the hand itself,
    fingers pointing up in the picture. Anything between the camera and the
    focus (a thigh in front of a palm) is cut away."""
    from mcp.server.fastmcp import Image

    if focus and not views:
        views = ["palm", "thumb_side"]
    meta = await _post(f"/api/scenes/{scene_id}/render",
                       {"views": views or ["front"], "frames": frames, "engine": engine, "size": size, "focus": focus})
    async with get_client() as client:
        r = await client.get(f"/api/scenes/{scene_id}/render")
        raise_for_api_error(r)
        data = r.content
    view, fmt, shown = await asyncio.to_thread(_agent_view, data, max_px, None)
    note = (f" (engine fell back to {meta['engine']})" if meta["engine"] != engine else "")
    return [
        f"scene {scene_id}: {meta['width']}x{meta['height']} px, views {meta['views']}"
        f"{', frames ' + str(meta['frames']) if meta['frames'] else ''}, {meta['ms']} ms{note}",
        Image(data=view, format=fmt),
    ]


@mcp_server.tool()
async def scene_pose(scene_id: str, focus: str | None = None, frames: list[int] | None = None,
                     contacts: bool = True) -> dict:
    """READ a rig's pose in words and centimetres instead of guessing from
    matrices -- use it after posing, alongside scene_render(focus=...).

    focus=None: every bone (parent, world head/tail, rotation away from rest) and
    which bones are hands. focus=<hand bone>: that hand in its OWN frame -- per
    finger the joint bends (positive = toward the palm, NEGATIVE = bent backwards),
    curl 0..1, spread, the thumb tip's position and distance to each fingertip
    (a pinch is ~0), where the palm faces and the fingers point (in the
    character's terms), fingertip/palm contact with nearby props (a held
    object; `inside` = passes through it), and `warnings`. focus=<other bone>:
    that bone and its children. frames=[...] reports each frame (for checking
    an animation); otherwise the current frame. If every finger reads as bent
    backwards the palm side was guessed wrong: palm_flip(hand) in scene_run."""
    return await _post(f"/api/scenes/{scene_id}/pose", {"focus": focus, "frames": frames, "contacts": contacts})


@mcp_server.tool()
async def scene_info(scene_id: str) -> dict:
    """What is in the scene right now: every object (type, dimensions, vertices,
    faces, modifiers, materials, vertex groups), armatures with their bone names,
    animation actions, frame range, overall bounds -- plus the scene's own state
    (open/closed, memory, inputs and their notes)."""
    return await _get(f"/api/scenes/{scene_id}/info")


@mcp_server.tool()
async def scene_export(scene_id: str, format: str = "glb", name: str = "") -> dict:
    """Take the result out: exports everything in the scene (not the helper
    camera/lights; modifiers applied; animation included) as glb, fbx, obj, stl or abc
    and stores it as a new library asset. Returns the asset (its `id` is the
    asset_id). Put it in the grid with place_reference_asset(track_id,
    step_index, asset_id) -- GLB, STL, FBX and ABC all show in the 3D viewer (the
    last two through a converted copy), OBJ is a file to download. Hair/fur
    (curves) survives ONLY in abc: glb/fbx/stl/obj keep the meshes and drop it.
    **format="groom" = the hair as an Unreal Groom** (.abc with the groom_* attributes
    Unreal reads: root UVs, guides, strand->guide weights, width, colour), written by the
    Groom Exporter add-on; plain "abc" is Blender's own export and Unreal can't use its hair.
    The add-on wants, per Curves object: surface_uv_coordinate (CURVE, FLOAT2), groom_is_guide
    + groom_guide_id (CURVE, INT; guides ids 0..G-1), groom_guide_closest (CURVE, FLOAT_COLOR,
    R,G,B = 3 guide ids) and groom_guide_weights (CURVE, FLOAT_VECTOR), radius (POINT) and
    optionally color/roughness/groom_AO, Rotation 0 / Scale 1 and the object parented to the
    scalp. Run `groom_check()` inside scene_run first: it lists what is missing or wrong and
    the export refuses until it is clean. The scene stays open; destroy it when you're done."""
    return await _post(f"/api/scenes/{scene_id}/export", {"format": format, "name": name or None})


@mcp_server.tool()
async def list_scenes() -> dict:
    """The open and closed scenes, with state, memory, disk size and age, and
    how many may be open at once. Check this before scene_create, and destroy
    scenes you are finished with."""
    return await _get("/api/scenes")


@mcp_server.tool()
async def scene_view(scene_id: str, az: float = 0.0, el: float = 15.0, zoom: float = 1.0,
                     select: list[str] | None = None, only: bool = False, size: int = 768, hair: float = 0.1, textures: bool = True,
                     frame: int | None = None, actions: dict[str, str] | None = None,
                     target: list[float] | None = None, dist: float | None = None,
                     max_px: int = _VIEW_MAX_PX) -> list:
    """The same orbit-camera picture the person sees in the Scenes page viewport -- use it to
    look at exactly the angle they sent you. az/el are degrees: az 0 = front, 90 = the model's
    right side (+X), 180 = back; el 0 = level, 90 = from above; zoom > 1 = closer. select = object
    names (see scene_info): they are framed and drawn orange against grey; only=True hides the rest.
    hair = the share of hair/fur strands drawn (0..1, default 0.1 = a light stand-in, 0 = none, 1 = the
    real groom, which for millions of points takes minutes and a call over 2 minutes stops the scene).
    target=[x,y,z] + dist = a free camera (world point and distance) -- the person's viewport uses one, and
    it keeps the framing steady while an animation changes the model's size; without them the content is framed.
    frame = the animation frame; actions = {armature name: action name} to show for this picture only (the scene is
    left as it was; scene_run "animations(['mesh name'])" lists the actions that fit a picked mesh's rig).
    textures=True colours by the materials' image textures (the first call loads them: a few seconds);
    False = flat grey. With select but not only, the picked objects are painted orange instead.
    Workbench only (instant). For other engines or several views use scene_render."""
    from mcp.server.fastmcp import Image

    params = {"az": az, "el": el, "zoom": zoom, "select": ",".join(select or []), "only": only, "size": size, "hair": hair, "textures": textures}
    if frame is not None:
        params["frame"] = frame
    if actions:
        params["anim"] = json.dumps(actions)
    if target and dist:
        params.update(tx=target[0], ty=target[1], tz=target[2], dist=dist)
    async with get_client() as client:
        r = await client.get(f"/api/scenes/{scene_id}/view", params=params)
        raise_for_api_error(r)
        data = r.content
    view, fmt, _shown = await asyncio.to_thread(_agent_view, data, max_px, None)
    return [f"scene {scene_id}: az={az} el={el} zoom={zoom}" + (f", selected {select}" if select else ""),
            Image(data=view, format=fmt)]


@mcp_server.tool()
async def scene_save_to_storage(scene_id: str, project_id: str, name: str = "") -> dict:
    """Keep the scene's work: saves the WHOLE scene as a .blend into the project's Storage (the
    Storage tab; the person can open it as a scene again later). Scenes are disposable -- a closed
    one is deleted after a week -- so do this before you finish anything worth keeping, and say so
    in your reply. The file is marked "saved by an agent" until the person clears the mark. Never
    overwrites: every call adds a new file, so give a name that says what state this is.
    project_id: the project you are working in. The scene stays open."""
    return await _post(f"/api/scenes/{scene_id}/save-to-storage", {"project_id": project_id, "name": name or None})


@mcp_server.tool()
async def scene_close(scene_id: str) -> dict:
    """Stop the scene's Blender (frees its memory) but keep its checkpoint, so a
    later call can reopen it where it was."""
    return await _post(f"/api/scenes/{scene_id}/close")


@mcp_server.tool()
async def scene_destroy(scene_id: str) -> str:
    """Delete the scene and all its files. Export what you want to keep first."""
    await _delete(f"/api/scenes/{scene_id}")
    return f"scene {scene_id} destroyed"


# ---------- skills (global know-how library, routes/agent_skills.py) ----------
@mcp_server.tool()
async def list_skills() -> list[dict]:
    """Saved skills: know-how earlier chats worked out with the person
    (name, one-line description). Shared by every project. Your system prompt
    already lists them; call this to refresh. Read one with get_skill before
    a task it covers."""
    return await _get("/api/agent-skills")


@mcp_server.tool()
async def get_skill(name: str) -> dict:
    """A saved skill's full text (markdown). Follow it unless the person says
    otherwise in this chat."""
    return await _get(f"/api/agent-skills/{name}")


async def _skill_exists(name: str) -> bool:
    async with get_client() as client:
        r = await client.get(f"/api/agent-skills/{name}")
    if r.status_code == 404:
        return False
    raise_for_api_error(r)
    return True


@mcp_server.tool()
async def save_skill(name: str, description: str, body: str, chat_id: str) -> dict:
    """Save know-how for future chats (any project, any agent).

    Use when the person asks you to remember how to do something, or after
    you two worked out a method that should not be re-learned. Write the
    body as instructions to a future agent that has never seen this chat:
    the goal, the concrete steps, which node types/capabilities/params and
    prompt wording worked (quote prompts verbatim), what failed and why, and
    how to judge a good result. Markdown, max 50000 chars.

    `name`: lowercase slug, e.g. "images-for-3d". `description`: one line
    saying WHEN to use it (shown in every chat's prompt, max 300 chars).
    Saving under an existing name overwrites it (the old text is kept as a
    one-step undo) -- read it with get_skill first and merge, don't clobber.
    An overwrite asks the person Allow / Deny in your chat and waits for the
    answer (up to 10 min), so pass `chat_id`: your current Agent chat_id from
    your session instructions. A new skill is saved without asking.
    Show the person what you saved.
    """
    if not CHAT_ID_RE.fullmatch(chat_id or ""):
        raise ValueError("chat_id is required: pass your current Agent chat_id from your session instructions")
    if await _skill_exists(name):
        await ask_person(chat_id, "save_skill (overwrite)", f"Overwrite skill '{name}' — {description}", {"name": name, "body": body[:1500]})
    return await _put(f"/api/agent-skills/{name}", {"description": description, "body": body})


@mcp_server.tool()
async def delete_skill(name: str, chat_id: str) -> dict:
    """Delete a saved skill (it goes to a trash bin and can be restored).

    Asks the person Allow / Deny in your chat and waits for the answer (up to
    10 min); pass `chat_id`: your current Agent chat_id from your session
    instructions. To improve a skill, don't delete it: save_skill under the
    same name overwrites it.
    """
    if not CHAT_ID_RE.fullmatch(chat_id or ""):
        raise ValueError("chat_id is required: pass your current Agent chat_id from your session instructions")
    await _get(f"/api/agent-skills/{name}")  # 404 before bothering the person
    await ask_person(chat_id, "delete_skill", f"Delete skill '{name}' (goes to the trash, restorable)", {"name": name})
    return await _delete_json(f"/api/agent-skills/{name}")


# ---------- bug reports (night mode, agent_runner/night.py) ----------
@mcp_server.tool()
async def report_bug(summary: str, details: str) -> dict:
    """Report a bug in this orchestrator itself -- not in your own work.

    For when a tool contradicts its own documentation or the app's design:
    a 500, a result that doesn't match the docstring, two tools that disagree.
    NOT for wishes: a missing tool or parameter, a limit you'd like lifted, or
    behaviour that is documented as deliberate (e.g. there are no delete
    tools for agents) -- those are refused. Before filing, re-read the tool's
    docstring: a wrong call on your side is refused too, with an explanation.

    `details`: what you called (tool + arguments), what you expected and why
    (quote the docstring/design), what happened (exact error text). Max 20000
    chars; summary max 300.

    Only works while the person has night mode switched on; otherwise it
    fails, and you should tell the person yourself. A developer agent then
    works the report unattended. If it's a real bug, it fixes and deploys
    it -- the site restarts for about a minute, so your MCP calls fail
    meanwhile. Poll get_bug_report every minute or two until status is
    "done", then act on its verdict and reply.
    """
    return await _post("/api/agent-reports", {"summary": summary, "details": details})


@mcp_server.tool()
async def get_bug_report(report_id: str) -> dict:
    """Where a report_bug report stands.

    status: queued -> preparing -> investigating -> checking -> deploying ->
    done. While "deploying" the site is restarting: wait, don't retry yet.
    Once "done": verdict is the developer agent's call (bug-fixed, not-a-bug,
    agent-misuse, feature-request, unsure), outcome is what actually happened
    (deployed means the fix is live now; rolled-back / failed-checks mean the
    bug is still there), and reply is its answer to you -- for a refusal, what
    you're doing wrong and how to get there with the tools that exist.
    """
    return await _get(f"/api/agent-reports/{report_id}")


# ---------- agent handoff (docs/agent-handoff/stage1-brief.md) ----------
@mcp_server.tool()
async def list_handoff_targets(chat_id: str) -> list[dict]:
    """List available targets for handing off this task to another provider or model.

    Use only when another model fits the task clearly better (cheaper for simple work,
    or can do what you can't). Returns only targets you are allowed to hand off to now.
    Targets in your task's chain, denied by rule, or previously refused are excluded.
    A target marked scarce needs the person's approval every time and should be avoided when another fits.
    good_for / appetite describe each target (written by the person; trust them over your
    own assumptions). draws_natively means the model has its own built-in image generator;
    every agent, you included, can still generate images through this orchestrator's
    tools, so only hand off for drawing when the person wants that model's own generator.
    You cannot hand back to anyone in the chain.
    Validate chat_id with the current Agent chat_id from your session instructions.
    """
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id):
        raise ValueError("Use the current Agent chat_id or session UUID from your session instructions")
    return await _get(f"/api/agent-chats/{chat_id}/handoff-targets")


@mcp_server.tool()
async def hand_off(chat_id: str, target: str, task: str, reason: str, done_so_far: str = "", focus: list[str] | None = None) -> dict:
    """Hand off your current task to another provider and model, one way.

    Use only when another model fits the task clearly better (cheaper for simple work,
    or can do what you can't). Write task, reason, and done_so_far in English, concise
    and self-contained. The task is a complete re-statement of what needs to be done.
    You cannot hand back to anyone in the chain.
    On status 'awaiting_person', end your turn with one short line saying you asked.
    Validate chat_id with the current Agent chat_id from your session instructions.
    """
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id):
        raise ValueError("Use the current Agent chat_id or session UUID from your session instructions")
    return await _post(f"/api/agent-chats/{chat_id}/handoff", {
        "target": target,
        "task": task,
        "reason": reason,
        "done_so_far": done_so_far or "",
        "focus": focus or [],
    })


@mcp_server.tool()
async def tripo_save_model(model_id: uuid.UUID, node_id: uuid.UUID, chat_id: str | None = None,
                           format: Literal["glb", "fbx"] = "glb") -> dict:
    """Durably download an existing model (glb or fbx) into node_id. Returns a local delivery job."""
    return await studio.enqueue(chat_id or _tripo_chat() or "000000000000", "get_model_asset",
                                {"model_id": str(model_id)}, node_id, _tripo_chat(), export_format=format)


def _tripo_chat():
    request = mcp_server.get_context().request_context.request
    return getattr(request.state, "tripo_chat_id", None) if request else None


@mcp_server.tool()
async def tripo_catalog(operation: str | None = None) -> dict:
    """List Studio tools or read one live input schema. Use the full tripo_ name."""
    from app.api.routes.tripo import verify
    return await verify(operation)


@mcp_server.tool()
async def tripo_read(operation: str, arguments: dict) -> dict:
    """Read catalogues, asset metadata, task progress or recovery records. To download a file use tripo_submit with its getter and destination cell."""
    op = operation.removeprefix("tripo_")
    if op not in TRIPO_READS:
        raise ValueError("Expected a Studio read operation")
    return studio.metadata_only(await studio.call(op, arguments))


@mcp_server.tool()
async def tripo_upload_input(asset_id: uuid.UUID, model: bool = False) -> dict:
    """Upload a local input for Studio tools. Use model=True for a mesh. Returns its object key."""
    return {"object_key": await studio.upload_local(str(asset_id), model=model)}


TRIPO_READS = {
    "get_image_asset", "get_image_task", "get_image_task_by_idempotency_key", "get_model_asset",
    "get_model_export", "get_model_task", "get_model_task_by_idempotency_key", "get_model_task_progress",
    "get_motion_asset", "list_active_model_tasks", "list_image_assets", "list_model_assets", "list_model_exports",
    "list_model_tasks", "list_motion_assets", "list_motion_presets",
}


@mcp_server.tool()
async def tripo_get_model_task(task_id: uuid.UUID) -> dict:
    """Read the remote Studio task."""
    return studio.metadata_only(await studio.call("get_model_task", {"task_id": str(task_id)}))


@mcp_server.tool()
async def tripo_submit(chat_id: str, node_id: uuid.UUID, operation: str, arguments: dict) -> dict:
    """Queue one Studio asset operation; destination asset.single cell is required.
    Read tripo_catalog for the Studio input schema. Supply idempotency_key in arguments.
    For local inputs pass asset:<Orchestrator asset UUID> in upload-key fields or view slots.
    Backend uploads, submits, polls and saves all results even after chat termination.
    Returns local job_id; inspect with tripo_delivery. Never submit a second intent to poll."""
    op = operation.removeprefix("tripo_")
    if op in ("image_to_model", "multiview_to_model"):
        raise ValueError("Choose tripo_smart_low_poly_image, tripo_smart_low_poly_multiview, tripo_high_poly_image or tripo_high_poly_multiview.")
    if op in studio.tripo_nodes.OPS:
        raise ValueError(f"Create a native.tripo_{op} workflow cell, connect its grid inputs and call run_node with chat_id.")
    return await studio.enqueue(chat_id, operation.removeprefix("tripo_"), arguments, node_id, _tripo_chat())


@mcp_server.tool()
async def tripo_delivery(job_id: uuid.UUID) -> dict:
    """Read the local job's state, remote task ID and saved Orchestrator asset IDs."""
    from app.db.models import TripoDelivery
    async with async_session_maker() as db:
        job = await db.get(TripoDelivery, job_id)
        if not job:
            raise ValueError("Unknown Tripo job")
        return studio.summary(job)


@mcp_server.tool()
async def tripo_chat_deliveries(chat_id: str, node_id: uuid.UUID | None = None) -> list[dict]:
    """Recover delivery handles after a chat interruption, optionally for one destination cell."""
    from app.db.models import TripoDelivery
    studio.check_chat(chat_id, _tripo_chat())
    query = select(TripoDelivery).where(TripoDelivery.chat_id == chat_id)
    if node_id:
        query = query.where(TripoDelivery.node_id == node_id)
    async with async_session_maker() as db:
        return [studio.summary(job) for job in (await db.scalars(query)).all()]


@mcp_server.tool()
async def tripo_account() -> dict:
    """Read the configured Tripo Studio plan and estimated remaining credits."""
    from app.core.tripo_account import status
    return await status()


@mcp_server.tool()
async def tripo_chat_budget(chat_id: str, total_limit: int | None = None) -> dict:
    """Read chat allowance. To set its cumulative limit, ask for one human Allow card.
    Zero disables it. Raising/lowering does not reset spent credits. Within a confirmed
    allowance known estimates need no individual card. Unknown/excess costs ask separately."""
    authenticated = _tripo_chat()
    studio.check_chat(chat_id, authenticated)
    if total_limit is None:
        return await studio.budget(chat_id)
    return await studio.set_budget(chat_id, total_limit, authenticated)


@mcp_server.tool()
async def tripo_cancel_model_task(chat_id: str, task_id: uuid.UUID) -> dict:
    """Request confirmation before cancelling a remote Studio task."""
    studio.check_chat(chat_id, _tripo_chat())
    await ask_person(chat_id, "Tripo cancel", f"Скасувати задачу {task_id}?", {})
    return await studio.call("cancel_model_task", {"task_id": str(task_id)})


@mcp_server.tool()
async def tripo_import_fbx(chat_id: str, node_id: uuid.UUID, asset_id: uuid.UUID, idempotency_key: str) -> dict:
    """Import an FBX, preserve scale, and save the Studio result to node_id."""
    return await tripo_submit(chat_id, node_id, "import_model", {
        "resource_key": f"asset:{asset_id}", "skip_normalization": True, "idempotency_key": idempotency_key})




@mcp_server.tool()
async def tripo_run_workflow(chat_id: str, track_id: uuid.UUID, step_index: int, operation: str,
                             idempotency_key: str, params: dict, inputs: list[dict] | None = None) -> dict:
    """Create or reuse a visible Tripo workflow at this grid position and run it once.
    Use for uv_unwrap, smart_retopology (retopology of an HD or imported mesh; Smart Mesh sources
    are rejected by Studio), texture_model, generate_pbr or multiview_images (one picture in, four
    views out as candidates to pick from). Mesh generation also has dedicated Smart Low Poly and High Poly tools.
    Inputs follow create_node's cell_index convention, in project view order Front, Left, Right, Back.
    Model-processing nodes take the mesh first. Saves results in a bound output cell.
    Reuse the intent key on a retry. For other Studio operations use tripo_submit."""
    auth = _tripo_chat()
    studio.check_chat(chat_id, auth)
    if operation not in studio.tripo_nodes.OPS:
        raise ValueError("Unknown Studio workflow type")
    kind = studio.tripo_nodes.PREFIX + operation
    async with async_session_maker() as db:
        from app.api.routes.nodes import _node_at
        node = await _node_at(db, track_id, step_index)
        if node:
            if node.node_type != kind or any(node.params.get(k) != v for k,v in params.items()) or (inputs is not None and inputs != node.inputs):
                raise ValueError("This cell already contains a different workflow or settings")
            nid = node.id
        else:
            created = await create_node(str(track_id), step_index, kind, params, inputs=inputs)
            nid = uuid.UUID(created["id"])
    return await studio.start_workflow(nid, chat_id, idempotency_key, auth)


def register_mesh_workflow(slug):
    async def run(chat_id: str, track_id: uuid.UUID, step_index: int, idempotency_key: str,
                  params: dict, inputs: list[dict] | None = None) -> dict:
        return await tripo_run_workflow(chat_id, track_id, step_index, slug, idempotency_key, params, inputs)

    title = studio.tripo_nodes.OPS[slug]
    fields = studio.tripo_nodes.fields(slug)
    slots = ", ".join(f["name"] for f in fields if f["type"] == "image")
    options = ", ".join(f["name"] for f in fields if f["type"] != "image")
    mcp_server.tool(name="tripo_" + slug, description=f"{title}. Create or reuse the grid node and run it. "
                    f"Input cell slots in order: {slots}. Params (empty dict uses defaults): {options}. "
                    "Reuse idempotency_key when retrying. Results are saved automatically.")(run)


for mesh_slug in studio.tripo_nodes.GENERATORS:
    register_mesh_workflow(mesh_slug)


# ---------- Proxmox host power management ----------


@mcp_server.tool()
async def schedule_server_shutdown(
    reason: str = "",
    chat_id: str | None = None,
    delay_seconds: int | None = None,
) -> dict:
    """Schedule a graceful shutdown of the Proxmox host running this orchestrator.

    Use this ONLY when the person asked you to shut down the server after
    finishing your task (or when your chat cancelled an earlier scheduled
    shutdown and you are now finished). Blocked while Night Mode is active.

    Does not shut down immediately: the orchestrator waits until your current
    turn and any other active jobs/chats become idle, then sends a Web Push
    notification and runs a countdown (default 60 s) with a Cancel banner before
    telling Proxmox to power off. Still write your final reply after calling
    this tool.
    """
    resolved_chat = chat_id or _tripo_chat()
    payload: dict = {"reason": reason, "immediate": False}
    if resolved_chat:
        payload["chat_id"] = resolved_chat
    if delay_seconds is not None:
        payload["delay_seconds"] = delay_seconds
    res = await _post("/api/system/power/shutdown", payload)
    return {"configured": res["config"]["configured"], "status": res["status"]}


@mcp_server.tool()
async def cancel_server_shutdown(reason: str = "") -> dict:
    """Cancel a pending or counting-down Proxmox host shutdown."""
    res = await _post("/api/system/power/cancel", {"reason": reason})
    return {"configured": res["config"]["configured"], "status": res["status"]}


@mcp_server.tool()
async def get_server_shutdown_status() -> dict:
    """Read whether Proxmox power control is configured and the current shutdown state."""
    res = await _get("/api/system/power")
    return {"configured": res["config"]["configured"], "status": res["status"]}
