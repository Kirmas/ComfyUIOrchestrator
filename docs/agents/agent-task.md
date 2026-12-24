## Agent task node (`native.agent_task`, `backend/app/core/agent_task.py`)

A node that hands its job to an agent instead of running a model -- "an
alternative to chat" in the grid. All six inputs (`input_1..6`, type `file`,
optional) take any asset; the person writes `instruction`; running it opens an
ordinary **project chat** (visible in the Agent tab, followable and stoppable
there), gives it the task and the input assets' **ids**, and waits. Whatever the
agent passes to the MCP tool `finish_task` becomes the node's output (several =
an `asset.select` picker;
a replacing `finish_task` re-types the cell by the new count -- an `asset.single`
holding two files draws nothing). The node never touches Blender itself; the agent
uses the same MCP tools any project chat has (`scene_*`, `view_asset`).

- **How it plugs into the worker** (`worker/tasks.py run_variant_job`), via
  opt-in attributes on a backend class rather than a special case: `agentic`
  (slots arrive as `AssetInput` ids, not bytes -- no 140 MB mesh loaded just to
  pass its id -- plus a `_task` dict with node/project/job), `job_timeout_s =
  None` (no artificial time limit -- the agent works until it finishes, errors,
  or the person stops it), `retryable = False` (**automatic retries are off on
  purpose**: a retry would start a second agent on the same job and spend tokens
  twice), and `recoverable = True` (shared with `ComfyUIBackend` so
  `recover_orphaned_jobs()` reconnects any external async backend uniformly).
- `submit()` returns at once with the **chat id as the job's external id**
  (so the page can link a running node to its chat) and a background watcher
  polls the chat every 3 s: finished by the agent's `finish_task`; one
  **nudge** if the turn ends without it; then error. Also errors on: chat
  ended as error/stopped, an approval nobody can give (120 s, chat stopped),
  runner unreachable 5x in a row.
- **The agent's reason lives on the Job, not the node**: the node's own message
  is the generic "all variants failed", so `NodeCell.tsx` shows
  `jobs[0].error` for agent tasks and loads jobs for a *finished* one too (they
  are otherwise read only while running) -- the chat link and the reason must
  survive a reload.
- **Result copy never deletes an input.** `result()` / `collect_assets()` copies
  each handed-in asset into the node and deletes it afterwards only if it is the
  agent's own temporary export (`meta.source == "blender_scene"`, no node); any
  other asset -- above all an *input* the agent passed straight back ("no change
  needed") -- is only copied. The asset delete route destroys the file
  unconditionally, so this guard is the only thing standing between an agent
  and the person's source asset.
- **Survives API restarts and accepts late results.** On startup,
  `recover_orphaned_jobs()` calls `AgentTaskBackend.reconnect()` for any
  `running` task (`Job.external_job_id` = chat id), restores `TASKS[chat_id]`,
  resumes `_watch()` (which sends a restart-aware nudge with `task_id` if the
  chat went `idle` or `error` while the API was down), and enqueues
  `_resume_orphaned_job()` (registered in `_running_job_tasks` so Cancel works
  after restart too). From the other side, if a task node already ended in
  `error` (never `cancelled` or `done`), `finish_task` accepts a late delivery
  by `task_id` or `node_id` with non-empty `asset_ids`, clears the error, and
  materializes the result via `materialize_late_agent_result()`.
- **Cancelling works for native nodes now**: `cancel_job` used to stop the
  worker's task and call `ComfyUIBackend.cancel` only when the job had a backend
  row, so a cancelled agent task kept running (and spending) -- found by the
  smoke test; it now calls the native backend's `cancel` too.
- Tests: `scripts/agent_task_unit_test.py` (watcher/reconnect logic with a
  scripted chat, fast) and `scripts/agent_task_smoke_test.py` (starts its own
  dev server + `scripts/fake_agent_runner.py`, which *plays the agent over the
  real MCP protocol* against live Blender scenes: result, input-not-deleted,
  agent says "can't" + late error override, agent goes silent -> nudge +
  node_id override, API restart mid-task, API restart while idle -> recovery
  nudge, cancel after restart -> chat stopped).
  Stop other dev servers first (two API processes over one scenes dir fight).
- Not built yet: the studio (view/angle/mask on the page).
