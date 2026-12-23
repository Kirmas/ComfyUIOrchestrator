## Sub-dashboards & smart pointers (`backend/app/api/routes/dashboards.py`)

A project is not one grid. A character is a dozen-plus separate pieces (the
character chart, an armour chart, a weapon chart…), so a grid can contain a
**smart pointer** — an `asset.subgraph` node — that opens its own separate
grid. This is *organisational decomposition*, not a performance trick.

- **A scope is (project, dashboard).** `Track.dashboard_id IS NULL` means the
  project's main grid, which is why this shipped with **no data migration** —
  every pre-existing track reads as "main" for free. `core/track_order.py`'s
  linked list is unchanged; only the key it filters by moved (`scope_of(track)`
  is how callers should derive it). Each scope has its own list head, its own
  `start_kind` origin (`core/grid_scope.py`), and its own layout.
- **A pointer is a reference, not containment.** Several pointers may open one
  dashboard, and a loop (A→B→A) is legal — diving in is one click and you come
  back through **navigation history** (`navStack`), not through structure. There
  is deliberately no menu listing every dashboard.
- **Reachability is structural, via ownership.** `Dashboard.owner_node_id` is
  the *main* pointer. A subgraph node can never leave the dashboard it was
  created in (`_ensure_same_scope`), and the main pointer can't be deleted while
  its dashboard holds anything — so main pointers form a spanning tree rooted at
  the main grid. Extra pointers are non-tree edges, hence always safe to delete.
  Deleting the main pointer of an *empty* dashboard auto-promotes another
  pointer, or deletes the dashboard if it was the last one.
- **Ownership can be transferred**, guarded by `_owner_chain_reaches_root`:
  walking the *ownership* chain (one FK per hop, not the pointer graph, which
  may loop). It rejects only the genuine hazard — handing a dashboard's
  ownership to a pointer reachable solely *through* that dashboard, which would
  close the chain into a ring cut off from the main grid. Legitimate cross-links
  are unaffected.
- **Copying a subgraph is split three ways, by what the thing is**
  (`POST /api/dashboards/{id}/copy` -> `core/subgraph_copy.py`). *Structure*
  (tracks, their order, step indices) is copied, and that IS the wiring --
  slot inputs are positional (`cell_index`), so nothing needs remapping.
  *Settings* (a workflow's template/params/slot refs/variants/backend/use_api)
  are genuinely copied, by the same `workflow_node_copy` the single-cell "⧉"
  gesture uses. *Content* is never copied: an asset cell that owns a picture
  comes across as a refasset on that same picture, a nested pointer as a second
  pointer at the same dashboard (no recursion), and each kind answers for
  itself via `AssetNodeBackend.copy_spec` -- the third member of that
  interface. And a workflow's own materialized output (`created_by_node_id`
  set, written in exactly one place, so it's precisely the "this is a generated
  result" flag) is **not reproduced at all**: it leaves a hole, deliberately,
  to be re-generated or re-wired left to right. A hole costs nothing because
  positional resolution tolerates an empty cell and picks up whatever is
  generated there later. The new dashboard inherits `start_kind` (column parity
  is per scope and step indices are copied verbatim) but not `result_asset_id`.
  Contents are copied *before* the target cell becomes a pointer, or a copy
  placed inside the dashboard being copied comes out holding a pointer at
  itself.
- **Cross-scope single-node moves are rejected outright.** Positions only mean
  something inside one grid, so relocating one node across scopes would strand
  its creator/output binding. Moving finished work between dashboards is meant
  to be a deliberate whole-track operation (not built yet).
- **An MCP agent reads a sub-dashboard the same way the frontend does: pass
  its id, don't look for a separate tool.** `get_project_recipe`/`list_tracks`/
  `create_track` (mcp/tools.py) take an optional `dashboard_id`, mirrored
  straight through to `GET /api/projects/{id}/recipe|tracks` and
  `POST /api/tracks`, which already had the parameter for the frontend's own
  navigation. A `recipe` read also now echoes each node's
  `subgraph_dashboard_id` (previously only on `GET /api/nodes/{id}`), so an
  agent can spot every nested pointer in one call instead of probing each
  asset node individually, and get the value to pass back in. Board tools
  (`get_board`, `list_board_items`) are unrelated -- a dashboard is a grid
  scope, not a `Board` row, and never accepts a dashboard id (2026-08-09
  gap report; fixed same day).
- **Until 2026-09-14, MCP had no tool that actually created a sub-dashboard.**
  `create_node(node_type="asset.subgraph")` made a node, but its
  `subgraph_dashboard_id` stayed permanently null -- a dead pointer, since the
  only thing that ever creates the nested `Dashboard` row is `POST
  /api/dashboards` (dashboards.py), which nothing in `mcp/tools.py` wrapped.
  Fixed by adding `create_dashboard`/`get_dashboard`/`rename_dashboard`/
  `copy_dashboard`/`add_pointer`/`set_dashboard_result`/`transfer_ownership` as
  thin wrappers over the existing routes, same pattern as every other tool
  here -- no new backend logic, just the missing surface. `create_dashboard`'s
  `name` also happens to be the only place in this app a grid *container* gets
  a name at all (a `Node`/`Track` has no name column); naming an individual
  node or track is a real gap, not an MCP one, and remains unsolved.
  `delete_node` is available for agent-created nodes (`is_agent_created=True`)
  so agents can clean up their own mistakes, but deletion is rejected if the
  user has verified/unmarked the node or created it manually. Still no
  `delete_dashboard`/`delete_track` tool. Found and fixed same day: `get_project_recipe` also used to
  inline `native.mask`/`native.transplant`'s `mask_png`/`transplant_png`
  base64 blobs (params of schema type `"mask"`/`"layer_mask"`) straight into
  every node's `params`, which is exactly the megabyte-blowup
  `list_node_types` already excludes baked defaults to avoid (see its
  docstring) -- a project with many painted cells could push one `recipe` read
  past several million characters. The route now reports only whether such a
  field is set, never its bytes.
