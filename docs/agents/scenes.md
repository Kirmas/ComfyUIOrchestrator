## Live Blender scenes (`backend/app/core/blender_scene.py`, `api/routes/scenes.py`, MCP `scene_*`)

A **scene** is a workshop an agent opens over some assets, works in for as long
as it needs, takes a result out of, and closes. One background Blender per scene
(`blender_scene_server.py` runs *inside* it, listening on a unix socket and
`exec`ing code in one persistent namespace), so 100 small edits cost ~8 ms
total instead of a Blender start-up each. This replaced the earlier `native.blender_script` node (GLB + a Python
script in, GLB out, one stateless Blender per run -- removed 2026-11-20): a
10-second animation would have needed dozens of such nodes, with no way to
look at the result between them.

- **State is files, not DB rows.** `<cache_dir>/scenes/<id>/` (`meta.json`,
  `scene.blend` checkpoint, `in/`, `renders/`, `blender.log`). No migration,
  nothing in the media dir (backup/GC treat every file there as an asset). A
  scene is disposable by design; what is worth keeping leaves through
  `export`, which makes an ordinary library `Asset` (`node_id` None, like an
  upload) -- the grid then references it (`place_reference_asset`).
- **Lifecycle is enforced by the manager, never trusted to the agent**: a
  checkpoint `.blend` is saved after every successful call; idle close after
  `blender_scene_idle_s` (checkpoint kept, deleted after
  `blender_closed_keep_days`); any call on a closed scene reopens it; at most
  `blender_max_scenes` open at once. A deploy restarts the API unit and systemd
  takes the Blender children with it, so a scene is "closed, checkpoint intact"
  afterwards (`recover()` at startup).
- **Memory is the real constraint** (measured, 10 GB box): a 6M-triangle mesh
  costs 2.1 GB to import and 5.7 GB to decimate inside Blender, which **never
  gives memory back**. Hence: inputs over `blender_simplify_over_tris` (1M) are
  simplified to ~300k *before* import, in a subprocess
  (`core/mesh_simplify.py`, numpy GLB parser + `fast-simplification`; 6M->300k
  in 5 s; single plain mesh only -- anything rigged/animated/multi-part is left
  alone and the input's `note` says why); a scene above `blender_scene_soft_mb`
  is restarted from its checkpoint after a call (the reply says `recycled`;
  python variables are lost, the scene is not); above `blender_scene_hard_mb`
  it is killed *mid-call* by the 2 s sweeper; and below
  `blender_emergency_free_mb` of system memory the largest scene is killed to
  protect the API. Render defaults to **Workbench** (full 6M mesh in 0.8 s /
  1.2 GB; EEVEE needed 5 s and was what killed the old 5.8 GB VM).
- **The agent's code runs as the service user.** The child env is stripped
  (no `API_TOKEN`/DB URL) and `HOME` is the scene dir, but it can still read
  files the service can -- the person accepted this knowingly. Don't treat `scene_run` as sandboxed.
- **Hard-won correctness details** (each found by a test, don't undo):
  * Setting a camera's `location`/`rotation` does **not** update
    `matrix_world` until the depsgraph re-evaluates -- `set_view` calls
    `view_layer.update()`, otherwise `verts_under_mask` projects through the
    *previous* camera pose and selects the wrong vertices (looked like a
    working edit that moved a nose instead of an ear).
  * `verts_under_mask` only reaches the **camera-facing** surface (z-buffer
    visibility, vectorised -- a per-vertex ray cast is far too slow on
    millions of vertices). A mask is a "where" hint; the agent must `grow()` +
    `falloff()` before deforming or the back of a part is left behind.
  * Set render resolution *before* `set_view`/`render_to` (framing depends on
    aspect) and run `verts_under_mask` with the same camera/size the mask was
    painted on.
  * The checkpoint save happens *outside* the stdout capture so Blender's
    "Saved copy as ..." doesn't pollute what the agent reads; tracebacks drop
    the server's own frames and quote the agent's lines via `linecache`.
  * Start children through `core/child_process.py`, never
    `asyncio.create_subprocess_exec`: under uvloop that is a plain fork, which
    hung the whole site when a video preview had been made before (2026-12-24;
    `scripts/child_process_after_video_test.py`).
  * Never run two API processes over one `scenes` dir: each sweeper enforces
    its own limits on *every* scene it sees (a second dev server with a
    700 MB cap silently killed the first one's scenes -- 2026-11-20).
- **Hands** (2026-11-21): agents animate bodies fine but kept botching fingers --
  bone roll differs per rig, so a guessed local axis curls a finger sideways or
  backwards, and a hand is a few pixels on a full-body render. Hence, all in
  `blender_scene_server.py`: a per-hand frame (along / across-to-thumb / out of
  the palm) found from the skeleton, never from bone axes or names (names only
  help say which chain is which finger; unnamed rigs are classified by
  geometry; palm side from the rest pose, `palm_flip` overrides);
  `pose_hand`/`pose_finger` (curl 0..1, spread) built on it; `pose_report` /
  MCP `scene_pose` reads bends back signed (negative = backwards) with
  warnings and prop contacts; `scene_render(focus=<bone>)` closes up on a bone
  per frame with hand-relative views and a near clip so a thigh can't hide a
  palm. The hand view is `back_of_hand`, not `back` (that name is a world
  view). Pose bones come back as a **new Python wrapper on every access** --
  compare by `.name`, never `is` (an `is` check walked finger chains up to the
  root and the thumb preset rotated the whole arm).
- `scripts/blender_scene_smoke_test.py http://127.0.0.1:8011 dev-local-token`
  checks the whole thing end to end (builds its own 1.2M-triangle sphere and a
  painted mask); `--extras-only --idle --hard` against a server started with
  `BLENDER_SCENE_IDLE_S=6 BLENDER_SCENE_HARD_MB=700` checks idle close and the
  memory kill.
- **The Scenes page** (`frontend/src/components/Scenes.tsx`, tab "Scenes"): every
  scene with its picture, inputs (and the simplification note), RAM now/peak,
  disk size, last activity, and Details / Close / Delete (+ "delete all
  closed") -- so nothing ever needs an SSH session to clean up. The tab exists
  only when `GET /api/scenes` says `available` (Blender found), same rule as the
  Blender node type. Picture URLs carry `?token=` like assets (an `<img>` can't
  send a header) and are added by the route **only for the page, not for an MCP
  agent's calls** (`X-Actor: agent`) -- an agent has no use for a URL and
  shouldn't get the token in its context. "Details" is disabled for a closed
  scene because `GET /{id}/info` *reopens* it (it asks the live Blender).
  Verified without a browser (none can run on this box: no libnss3) by
  server-rendering the components with real API data in both languages.
