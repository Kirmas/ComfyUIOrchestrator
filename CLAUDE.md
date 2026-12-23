# ComfyUI Orchestrator — context for Claude Code

Product overview: [README.md](README.md). This file holds what every change needs. **The details, hard-won pitfalls and tests of each area are in `docs/agents/`: read the file of an area BEFORE changing it.** Where they disagree with the code, the code is right.

| Area | File | Code |
|---|---|---|
| Grid, nodes, tracks, comments, modals in cells | [grid.md](docs/agents/grid.md) | `Grid.tsx`, `NodeCell.tsx`, `routes/nodes.py`, `core/asset_types.py`, `core/node_types.py` |
| Sub-dashboards, smart pointers | [dashboards.md](docs/agents/dashboards.md) | `routes/dashboards.py`, `core/subgraph_copy.py` |
| Live Blender scenes on this server (`scene_*`) | [scenes.md](docs/agents/scenes.md) | `core/blender_scene*.py`, `routes/scenes.py`, `Scenes.tsx` |
| Hair / Groom, FBX, GLB, Alembic | [meshes.md](docs/agents/meshes.md) | `core/*_convert.py`, `core/mesh_view.py`, `blender_addons/` |
| Unreal / Blender plugins, live view from the PC | [bridge.md](docs/agents/bridge.md) | `core/bridge.py`, `routes/bridge.py`, `bridge_plugins/`, `LiveView.tsx` |
| Claude on the person's PC | [pc-agent.md](docs/agents/pc-agent.md) | `agent_runner/pc_*.py`, `bridge_plugins/pc/` |
| Agent task node | [agent-task.md](docs/agents/agent-task.md) | `core/agent_task.py` |
| Idea board, `{tag}` macros | [board.md](docs/agents/board.md) | `routes/boards.py`, `Board.tsx`, `core/idea_macros.py` |
| MCP server | [mcp.md](docs/agents/mcp.md) | `backend/app/mcp/` |
| Agent chats, dock, handoff, night mode, ComfyUI log | [agent-chats.md](docs/agents/agent-chats.md) | `agent_runner/`, `AgentChat.tsx`, `core/comfy_log.py` |
| Dev environment, deploy by hand, server | [deploy.md](docs/agents/deploy.md) | `deploy/` |

**Keep this file short.** It is loaded into every dev chat and sent again in full whenever it changes. New knowledge goes into the area's file; here only a rule every change needs, written once, at the end of the work.

## Words

- **Grid**: rows = tracks, columns = steps, strictly alternating `asset` / `workflow`. A cell's place is always its `track_id` + `step_index`, never a visual offset. A **refasset** points at a picture elsewhere; a **subgraph** opens another grid (a dashboard).
- **Board**: free-form stickers, a separate view; its x/y are its only truth. The grid only references board assets.
- **Scene**: a background Blender on this server. **Bridge**: plugins in the person's own Blender / Unreal. **Runner**: `comfy-agent-runner`, which runs the chats.

## Rules that hold everywhere

- Nothing creates a grid cell the person didn't ask for.
- Per-kind behaviour lives in one class per kind (`core/asset_types.py` + `assetNodes.ts`, `core/node_types.py`), not in `if node_type ==` chains.
- The backend decides, the frontend shows: grid rules are checked in the routes, and MCP tools call those same routes.
- A modal opened from a grid cell goes through `createPortal(..., document.body)` with the class `image-modal-backdrop`.
- When a mesh converter's output changes, bump `mesh_view.VIEW_VERSION`, or browsers keep the old one.
- Never run two API processes over one `scenes` directory.
- Bridge plugins and the PC never get the site's `API_TOKEN`. A deploy also updates the program on the person's PC by itself (not the Blender / Unreal plugins).
- UI texts exist in both `locales/uk.ts` and `locales/en.ts`.

## Where the code runs, and deploying

- `~/comfy-orchestrator` is the development copy. Live: `/opt/comfy-orchestrator`, user `orchestrator`, unit `comfy-orchestrator-api`, `http://192.168.0.3:8000/`. Nothing syncs by itself.
- Deploy: `deploy/deploy.sh` (passwordless; builds the frontend, syncs, migrates, restarts). It stops running generations and closes open Blender scenes (checkpoints survive), so check first that nothing is running. Then check `/api/health` and `/api/logs`.
- `deploy/deploy.sh backup` before anything structural (migrations, tracks, node binding).
- It doesn't restart the runner: changes in `agent_runner/` need `systemctl --user restart comfy-agent-runner`, which the person does.
- Migrations: try them on the real Postgres inside `BEGIN … ROLLBACK` first; the chain doesn't run on SQLite (build a dev DB with `Base.metadata.create_all`). `backend/dev.db` may lag behind the models: use a scratch `DATABASE_URL`.
- Python for tests: `backend/.venv/bin/python scripts/...`. No browser can run on this box.
- Git: `main`, commit and push only when the person asks.

## Code style

- Avoid unjustified code duplication. Before writing similar logic in a second place, check whether an existing helper already does it (or could, with a small generalization) and reuse it instead of re-deriving it inline.
- When the same piece of logic is genuinely needed in more than one spot, extract it into a shared function/class (e.g. `workflowMatching.ts`, `cropUtils.ts` on the frontend) rather than copy-pasting — even across a backend/frontend split, mirror the same computation rather than let two implementations drift.
- This applies to logic/computation, not to UI/JSX that merely looks structurally similar but serves a different purpose (e.g. a "define a new field" checkbox+label row vs a "match an existing field" dropdown row) — don't force those into one shared component just because they share a shape; only extract when the *duplicated part itself* (e.g. the actual `<select>` options/footer text) would otherwise be copy-pasted verbatim.
