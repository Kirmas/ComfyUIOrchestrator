## Hair for Unreal: the Groom Exporter add-on (`backend/app/blender_addons/`)

`scene_export(format="groom")` writes hair as an **Unreal Groom** `.abc` (strands + guides + root UVs + `groom_*` attributes) through the third-party *Groom Exporter* add-on (Turbocheke, paid; `GroomExporter_v0.2.0_patched.zip` with our fixes, instructions in the person's `GroomExporter_Guide.md`). Blender's own `abc` export drops all of that -- so plain `abc` is a viewing cache, `groom` is what Unreal gets. Pieces:
- The add-on dir and its **Linux PyAlembic** (the zip only has Windows `.pyd`) are **gitignored** (paid code, 55 MB) but `deploy.sh` copies them with the rest of `backend/app/`. A fresh box rebuilds the libs with `scripts/build_pyalembic.sh` (~15 min, no sudo) and re-extracts the add-on's `.py` files from the zip into `blender_addons/GroomExporter/`. `groom_precheck.py` (the guide's section 9 script, made importable) is in git.
- Loaded lazily by `blender_scene_server.py` (`_groom()`), never at Blender start. `groom_check()` runs the guide's pre-export checks; `export_to(fmt="groom")` **refuses** an unclean groom with the reasons (1-point curves crash UE) and fills the add-on's attribute mapping from the default names (section 4) first. Unit scale -> the Groom scale multiplier automatically (metres -> 100).
- **Traps found, don't undo:** Blender ships its own `libImath`; a second copy with the same symbols **crashes Blender at dlopen**, so ours is built in its own namespace/name (`Imath_Groom`/`libImathGroom`). Boost 1.86's numpy bindings don't compile against numpy 2 (one-line patch in the build script). The add-on reads its attribute mapping from the *evaluated* object, whose copy of the property group stays stale until the original gets `update_tag()` -- without it a valid groom exported with no `groom_*` attributes at all and no error.
- Test: `scripts/groom_export_test.py http://127.0.0.1:8011 dev-local-token` (builds a groom in a live scene, exports, reads the `.abc` back with the same PyAlembic, checks the refusal path).

## FBX meshes (`core/fbx_convert.py`, `core/blender_fbx_to_glb.py`, `core/mesh_view.py`)

An FBX is stored untouched (`kind=mesh`, mime `model/fbx`, found by signature) and shown through a GLB that a background Blender converts once and `mesh_view` caches (`/view`, `/view?in_place=true`, `/view-info`). Blender's importer applies the file's units/axes; the glTF exporter writes metres/Y-up -- no user choice, by design. Kept: mesh, skeleton, skinning, materials, every clip (each action stacked as an NLA track). A file with a skeleton but no mesh gets thin skinned "sticks" along the bones. `in_place` flattens the root's *horizontal* location curves (horizontal judged from the bone's own rest orientation, not assumed x/y). A clip of one frame is a pose, not an animation (the viewer ignores it). A file may hold several models (the "cat" had two overlapping meshes + armatures): `view-info.meshes` feeds a dropdown that only hides nodes. Vertex counts come from the converted GLB, built in a background thread by `warm()` when a list read finds none. Pitfalls found: a new `BMVert.index` is -1 until `index_update()`; bones of an imported skeleton-only file are non-deforming and the exporter then drops the skin. No FBX export, no ABC, no retargeting (decided). A **GLB** gets the same view-info (clips, bones, meshes) read straight off its JSON chunk (`glb_stats.view_info_from_file`, no conversion; glTF has no fps, so it follows from the densest keyframe track) -- until 2026-11-22 the viewer only asked for FBX/ABC, so a GLB's clips (e.g. a rigged tail sent from Blender) played nowhere.

Tripo's GLBs are **meshopt-compressed** (gltfpack): the browser viewer and
Blender decode them, our own numpy readers only through
`core/glb_meshopt.py`, called from `mesh_simplify._accessor` -- read accessors
through that function, never straight from the BIN chunk (until 2026-12-22 the
agent's mesh preview and scene simplification failed on every Tripo mesh).
Test: `scripts/glb_meshopt_test.py`.

## Alembic (`core/abc_convert.py`, `core/blender_abc_to_glb.py`, `core/glb_writer.py`)

`.abc` (modern Ogawa container only, by signature; mime `model/alembic`) is stored untouched and viewed through a GLB from a background Blender, same pattern as FBX (`core/blender_convert.py` is the shared runner). It is a per-frame cache with no rig/materials; V1 shows the FIRST frame only. Meshes -> triangles, loose verts -> points, **hair (Blender `CURVES`) -> one LINES primitive per groom, written by our own `glb_writer.py`** because Blender's glTF exporter drops curves. Grooms are thinned for display: strands resampled to the same point count, ordered so ANY PREFIX is an even spatial sample (Morton order of the roots, then bit-reversed -- measured better than random, and far better than "first N in file order", which bald one side), and the primitive's glTF `extras` carry `{strands, strand_points, total_strands}`: the viewer's hair slider just sets the draw range (`applyHairRange`, `Mesh3D.tsx`), no reload. Only 25% (max 60k) of a big groom is sent. Strands are drawn **translucent** (alpha 0.2, `alphaMode BLEND`) with one colour per groom: opaque 1-px lines overlapped into a solid silhouette even at 2%. The two real groom files tested (93k strands, 250 frames declared) turned out to be **static** (file size = one sample; Blender sees zero movement), so animation was not built. Hair width (`radius`, 0..0.0055 in scene units) is ignored: it is far below a pixel; ribbons would cost ~3.5x the line data and look wrong edge-on.

**Unreal grooms are stored Unreal-side up (2026-11-22):** the Groom Exporter writes points the way Unreal reads them -- Z up, **Y negated**, cm -- while Blender's Alembic importer assumes Y-up, so a groom came out lying down and mirrored. A file carrying the signature `Groom Exporter` gets `_UE_GROOM_TO_BLENDER` (imported (x,y,z) -> (x,-z,-y)) before the usual Z-up->Y-up; the bridge add-on does the same (+ cm -> scene units) when such a file is imported back into Blender. Test: `scripts/groom_axes_test.py`.

**Cache gotcha (2026-11-22):** `/view` is served `Cache-Control: immutable`, so a changed converter's output under the same URL is never fetched by a browser that already has the old one (the groom stayed one flat colour). `mesh_view.VIEW_VERSION` names the cache dir AND is the `?v=` of the view URL; **bump it whenever a converter's output changes**. The frontend's thumbnail-still key includes it too. Blender scenes open and export every shown format (glb, fbx, stl, abc; obj export-only): hair survives only an `abc` export.

**Tripo file downloads**: the file host sits behind Cloudflare and on 2026-12-25 began
answering this server 403 while the person's browser got through. A job that has its
files is `downloading`: 403 stops it at once, other failures after `DOWNLOAD_TRIES`
with growing pauses (it used to retry every 30 s forever). The red cell then offers a
link for the browser, an upload of that file as the result, or one more try
(`TripoReadyFile.tsx`, `restart_download`), with no new export and no credits. Any upload
into that result cell finishes the run (`adopt_upload`); the Studio model ID is kept only
when the file name carries the export's task ID. Don't disguise the server as a browser. Studio's own site
may not list models made through MCP.

**Tripo pictures**: Studio takes at most 20 MB per image, so `tripo_jobs.upload_local`
sends a shrunken copy of a bigger one (`fit_image`); the asset is untouched.
`native.tripo_multiview_images` (one picture → four views) lands in an
`asset.select` picker, not `asset.single` (`tripo_nodes.PICKER_OPS`). Studio names none of
the four; `meta.view` comes from their order (`MULTIVIEW_RESULTS`).

**Smart Retopology** (`native.tripo_smart_retopology` → Studio `smart_low_poly_model`):
takes an HD or imported mesh (Studio rejects Smart Mesh/Nexus sources). Version labels
P2.0/P1.0 map to `P-v4.0-20261209` / `P-v3.0-20260909` (`RETOPO_VERSIONS`), not the
generators' Nexus ids; quads max 25000 / 10000, triangles 20000. Price and plan rules
(`smart_uv` → Pro, P2.0 → Starter) are in `tripo_jobs.cost` / `plan_error`.
