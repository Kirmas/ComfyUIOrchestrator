## MCP server (`backend/app/mcp/`)

An agent-facing MCP server runs **inside the same FastAPI process**, mounted at
`/mcp` (streamable HTTP), behind the same bearer `API_TOKEN` — `core/auth.py`'s
prefix check covers `/mcp` explicitly, which matters because the unit binds
`0.0.0.0`. Its tools live in `app/mcp/tools.py` and almost all of them call this
app's **own REST API in-process** via `app/mcp/client.py` (`httpx.ASGITransport`),
so route validation stays the single source of truth instead of being mirrored.

**One editor for a capability's text fields, not two.** `set_prompt` writes
the literal in one capability's ComfyUI `workflow_json` (redirected through
`prompt_leader_id` if this instance follows another's prompts) — genuinely
consulted at run time (`worker/tasks.py`'s `resolve_node_inputs`/
`core/template_engine.build_workflow`) for ANY untouched param, text or not,
mapped to a param_schema field or not: `build_workflow` only overwrites a
mapped input if `Node.params` already has that key, otherwise the graph's
own literal survives untouched. `set_node_params` only matters once an
instance's `Node.params` actually carries the key — before that, the graph
literal still wins regardless of what's in `param_schema`.
`find_editable_text_fields` (`core/workflow_analyzer.py`) reflects this: it
returns every text-shaped literal in `workflow_json`, marking
`is_variable=true` when the same (node_id, input_key) is also a param — that
flag is purely informational (so an editor can warn "a cell with its own
value won't be affected"), not a fork in which tool to use.

There used to be a second, parallel path here: a promoted field excluded
from the baked list and redirected to `PATCH .../variable-default`, which
wrote `NodeTemplate.param_schema`'s own field `default` instead. Traced and
confirmed **dead** for generation (2026-08-09) — `resolve_node_inputs` never
read it, `NodeCell.tsx`'s text field rendered `?? ""` not `?? field.default`,
and `chooseTemplate` seeds a fresh node's params from `NodeTemplate.defaults`
(a different, flat dict, always `{}` from `create_node_type`/MCP-authored
types) — never from any per-field `default`. It only ever changed what
`CapabilityTextFieldsModal` *displayed*, despite the UI's own hint string
claiming otherwise. Removed outright the same day, route and UI branch both
(`update_variable_default`, `CapabilityVariableDefaultUpdate`,
`variable_text_fields()`) rather than wired up, once it was clear the
original split ("baked" stops applying once a field is promoted, the
promoted field's own default takes over) had never actually been finished on
the generation side, and the literal was already the one thing that worked
for both cases anyway. An MCP tool for the dead path (`set_node_type_default`)
was briefly built, then removed the same day once this traced through.

Two mounting gotchas, both already fixed — don't reintroduce them:
- `FastMCP(..., streamable_http_path="/")`. The default is `/mcp`, which lands at
  `/mcp/mcp` once the sub-app is itself mounted at `/mcp`.
- A Starlette `Mount` only matches paths *below* its prefix, so exact `/mcp` never
  reaches it and falls through to the frontend's catch-all `StaticFiles` mount,
  which answers POST with **405**. `main.py` adds an explicit 307 redirect for the
  no-trailing-slash form. This only reproduces when `FRONTEND_DIST_DIR` is set —
  i.e. on prod but not on a bare dev run.

`mcp==1.28.1` is pinned deliberately: it's the first release with all published
transport advisories closed (unverified-session + DNS-rebinding in 1.27.2,
Host/Origin validation in 1.28.1). It requires `pydantic>=2.11`; pulling it in
also moved `fastapi` to 0.140.7 / `starlette` to 1.3.1, since starlette 0.41.x
carried seven unfixed advisories (including an SSRF in `StaticFiles`, which this
app uses to serve the frontend). `Pillow`/`python-multipart` were bumped for the
same reason. Note fastapi 0.140 represents included routers as `_IncludedRouter`
objects rather than flattening them into `app.routes` — route *counts* look
wildly different, but routing is unchanged.

## Video inspection (`core/video_info.py`)

- `get_candidates` and `view_asset` share `_render_asset_for_agent` (`backend/app/mcp/tools.py`),
  which renders video assets as timestamped JPEG contact sheets (default 12 frames)
  plus resolution/duration/fps/frame-count/codec/audio facts.
- `view_asset` also supports `start_sec`, `end_sec`, `frames` (1..24 sheet, 1..8
  when `separate=True`), `separate=True`, and `region=[left, top, right, bottom]`
  to inspect specific moments or details.
- **Keep `threads=1` on every PyAV `frame.to_image(threads=1)` call** — otherwise
  PyAV leaves a thread pool in thread-local storage that deadlocks `uvloop` `fork()`
  (see `core/child_process.py` and `scripts/child_process_after_video_test.py`).
- Tests: `scripts/video_info_test.py`, `scripts/child_process_after_video_test.py`.

## Google batch and the chat's Google allowance

- `run_nodes_batch` / the `batch` field of `native.google_image` use Gemini's Batch API (half price, up to 24 h).
  `core/google_batch.py` has its own loop: batch jobs are `running` Job rows marked `gbatch:<id>` and never
  enter the in-process queue (its few slots would be blocked for hours). Creating a batch isn't idempotent:
  a cut-off submission is adopted by display name, never resent.
- `core/google_budget.py`: `google_chat_budget` sets the person-approved dollars; `run_node`, `rerun_node` and
  `run_nodes_batch` reserve from it (5% overrun allowed), otherwise one Allow card. Settled at the real price.
- Test: `scripts/google_batch_test.py` (Google faked; the real API has not been exercised by it).
