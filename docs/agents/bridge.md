## Unreal / Blender bridge (`core/bridge.py`, `routes/bridge.py`, `app/bridge_plugins/`)

Two-way link to the DCC apps on the person's PC. The plugins dial **out** over
`WS /api/bridge/device/ws` (the PC opens no port); the socket carries only JSON
commands, files go over HTTP. **No queue, by the person's choice**: sending to
an app that isn't connected is a 409, never a job waiting for Unreal to open,
so all live state is the in-memory set of sockets. **Plugins never hold the
site's API_TOKEN** (the person rejected copying it as insecure): "Connect" in
the plugin makes an unauthenticated pairing request (in memory, 10 min, max 5
pending), the person approves it on the Settings page after checking the same
code shows in the app, and the plugin's poll receives its own **device key
exactly once** (`bridge_devices`, migration 0035, SHA-256 only; fixed 30-day
lifetime, then re-approve -- the person's call; revoke = delete row + drop its
socket). `core/auth.py` lets `/api/bridge/device/*` through and each route
checks the device key itself; a device key opens nothing else, and its file
download serves only assets that were sent to that device. Plugins reconnect
by themselves only with a key in hand -- a pairing request is always by hand,
and a 4401 close (expired/revoked) stops retrying. Orchestrator -> app: the
⇪ button in `FullSizeModal` (`BridgeSend.tsx`); Unreal imports into
`/Game/Orchestrator/<project>/`, Blender into the open scene at the 3D cursor,
and a re-send replaces in place (Blender keeps the moved transform). App ->
orchestrator: `POST /api/bridge/device/upload` makes a **library** asset
(`create_library_asset`, shared with the board upload) and optionally a
refasset on a new row at the bottom of the chosen graph, through the real
`/api/tracks` + `/api/nodes` routes with `get_client(agent=False)` -- the
person's cell, not an agent's. The plugins live in `app/bridge_plugins/` so a
deploy ships them and `GET /api/bridge/plugins/{blender|unreal}.zip` serves the
deployed version (Settings page links). Blender add-on: stdlib-only (own
minimal WebSocket client), extension format, tested headless
(`scripts/bridge_blender_test.py`; timers don't run headless, the test pumps
the queue; never `read_factory_settings` in it -- that disables the add-on).
Blender's "Send" exports more than the selection on purpose: the armature a selected mesh is skinned to/parented under (else glTF drops the skin -- horns arrived static), and it **bakes computed surfaces** (`_bake_surface_for_export`: Base Color / Metallic+Roughness / Normal driven by anything but an image straight in) through Cycles, because the glTF exporter only follows simple image->BSDF wiring and otherwise grabs the first image upstream (bracers arrived in their mask texture's colours); the graph is restored after. A selection containing **hair (Curves objects) goes as Alembic** -- glTF has no curves and the exporter drops them silently: as an **Unreal Groom** through the person's own Groom Exporter add-on when it is enabled on their PC (`groom.buttonexport`, x100 to cm, asset gets `meta.groom`). **Their node pipeline wins** (a `GroomExporterNode` tree whose Export Information node covers the selected hair): its own mapping and objects, only its 1-point-strand check blocks; our default mapping + pre-check (`groom_export`'s steps) is only the fallback for a file without one. Either way the exported objects get `update_tag()` + a view-layer update first -- the exporter reads the mapping off the evaluated copy, so a pipeline run inside the operator (`node_execution`) exported the *previous* mapping (missing groom_guide, leaked old fields); we run `export_preparation` ourselves instead. No add-on: Blender's plain single-frame Alembic with a warning. The mapping logic lives once in `blender_addons/groom_precheck.py` (`map_attributes`), and the Blender zip carries a copy of that file. The bakes skip non-mesh objects. Tests: `scripts/bridge_blender_bake_test.py`, `bridge_blender_hair_test.py`, `bridge_blender_groom_test.py`.
Unreal -> orchestrator meshes go as GLB with explicit glTF options (source model for static meshes so Nanite's fallback isn't what ships; skin/anims on; animations as FBX skeleton+clip). **Unreal's glTF exporter can't read Substrate** (the person's project: `r.Substrate=1`, materials on Interchange's `M_GLTF`): Base Color came out 0 = black. So the plugin also sends the material instances' own glTF-named texture parameters (BaseColorTexture, MetallicRoughnessTexture, NormalTexture...; `/InterchangeAssets/` placeholders skipped) as `tex_N` parts + `material_fixups`, and `core/glb_patch.py` writes them into the GLB's materials where the exporter left the slot empty. Every upload also carries `diagnostics` (per material: chain, shading model, Substrate/Material Attributes wiring, parameters) into `meta.bridge_diag` -- read it from the DB instead of asking for logs.
Unreal plugin: **C++, UE 5.8, cannot be compiled on this box** -- the person
builds it; compile errors come back by hand. Server: `scripts/bridge_smoke_test.py`.

### Showing the PC to an agent from the phone (`LiveView.tsx`, `live_view.py`, 2026-12-22)

The 🖥 button in a chat's composer. The purpose is telling an agent what to fix without walking to the PC, so everything ends the same way: a still, drawn on (`ImageMarkup.tsx`, also "Draw" on any chat picture), plus a folded note for the agent (`withPictureNotes`) with the selection and camera.
- **Blender: a live viewport from the ordinary add-on**, not a separate Blender and not geometry sent to the phone (both rejected by the person: the PC's GPU is the point). `GPUOffScreen.draw_view3d` works while the window is covered and draws every mode's overlays; JPEG frames over the bridge WebSocket, relayed by `WS /api/bridge/view/{client}/ws`, the page asks for the next frame only when one has arrived. JPEG and not video because the site is plain HTTP on the LAN, where browsers have no WebCodecs. A Cycles viewport can't be captured. Picking and lasso select in Blender for real. Test: `scripts/bridge_live_view_test.py` (needs a window, Xvfb is enough).
  **Mouse and keys act as in Blender itself** (`live_input.py`, client feature `input`; page: `blenderInput.ts`). Real input can't be put into a running Blender (`event_simulate` needs a start flag that turns the person's own mouse off), so turning / panning / zooming repeat the arithmetic of `view3d_navigate_*.cc` with the person's Preferences, a key is looked up in *their* keymap and that operator is run if it is on the `RUN` list (menus, modal tools and anything touching the file only answer `unsupported`), and G / R / S follow the mouse through the ordinary transform operators. Not covered: menus, brush strokes, gizmos, snapping, proportional editing, the active tool (left drag is always a box). `scripts/blender_live_input_test.py` makes every movement twice, by simulated real input and by ours, and compares; close the splash screen first or it eats the input. A page message must not have a field called `type`: the bridge envelope overwrites it (keys go as `key`).
- **Unreal** (kept separate from Blender on purpose): stills of the level viewport or any editor window + selected actors/assets (`OrchestratorView.cpp`); a live picture is Epic's own Pixel Streaming player in an iframe at the PC's address. `OrchestratorBridge 1.6.0` (`OrchestratorStream.cpp`, optional `PixelStreaming2`, feature `"stream"`) starts/stops Pixel Streaming 2 on demand (`full` / `level`), temporarily sets `AllowedOrigins="*"`, falls back port `80 -> 8080`, and only stops streams it started itself (compiled on the person's PC, UE 5.9.0).
- **"PC screen"**: the companion below takes stills of any window (`win_capture.py`, Windows only, never run here).
