"""The open 3D viewport, live on the orchestrator's page (a phone, usually).

The page sends small commands (turn, pick, lasso, switch mode); we answer with
JPEG frames of the viewport and a line of state. What it shows is this very
Blender: same scene, same mode, same selection -- picking on the phone really
selects here, and an agent then reads that selection.

Frames come from `GPUOffScreen.draw_view3d`, not from the screen: it draws the
overlays of every mode, works while the Blender window is covered, and lets the
page choose the resolution. It is one extra redraw per frame, so a frame is made
only when the page has consumed the previous one AND something changed.

Everything here runs on Blender's main thread except `_Encoder` (JPEG + send).
"""
import math
import os
import queue
import tempfile
import threading
import time

import bpy
from mathutils import Quaternion, Vector

from .live_input import Input, input_state

MODES = ("OBJECT", "EDIT", "SCULPT", "WEIGHT_PAINT", "VERTEX_PAINT", "TEXTURE_PAINT", "POSE", "SCULPT_CURVES", "PARTICLE_EDIT")
SHADINGS = ("WIREFRAME", "SOLID", "MATERIAL", "RENDERED")
SELECTION_GROUP = "orch_selection"
LIVE, STILL = b"\x00", b"\x01"
MAX_INDICES = 200


class _Encoder(threading.Thread):
    """Pixels -> JPEG -> socket, off the main thread. One slot: a frame that
    can't be sent yet is replaced by a newer one, never queued behind it."""

    def __init__(self, send):
        super().__init__(daemon=True)
        self.jobs = queue.Queue()
        self.send = send
        fd, self.tmp = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)

    def run(self):
        import OpenImageIO as oiio
        while True:
            job = self.jobs.get()
            if job is None:
                break
            pixels, quality, kind = job
            try:
                h, w = pixels.shape[:2]
                out = oiio.ImageOutput.create(self.tmp)
                spec = oiio.ImageSpec(w, h, 3, "uint8")
                spec.attribute("Compression", f"jpeg:{quality}")
                out.open(self.tmp, spec)
                out.write_image(pixels)
                out.close()
                with open(self.tmp, "rb") as f:
                    self.send(kind + f.read())
            except OSError:
                pass  # the socket went away; the connection loop handles it
            except Exception as exc:  # noqa: BLE001
                print(f"[orchestrator] live view: {exc}")
        try:
            os.unlink(self.tmp)
        except OSError:
            pass


class LiveView(Input):
    def __init__(self, send_json, send_bytes):
        self.send_json = send_json
        self.encoder = _Encoder(send_bytes)
        self.encoder.start()
        self.size = 1000
        self.quality = 72
        self.credit = 0
        self.dirty = True
        self.last_sig = None
        self.last_state = None
        self.last_seen = time.time()
        self.offscreen = None

    # ------------------------------------------------------------ plumbing --
    def close(self):
        self.do_cancel({})  # the page went away in the middle of a move
        if self.offscreen is not None:
            self.offscreen.free()
            self.offscreen = None
        self.encoder.jobs.put(None)

    @staticmethod
    def viewport():
        """The largest 3D viewport of any window: (window, area, region, space, region_3d)."""
        best = None
        for win in bpy.context.window_manager.windows:
            for area in win.screen.areas:
                if area.type != "VIEW_3D" or (best and area.width * area.height <= best[1].width * best[1].height):
                    continue
                region = next((r for r in area.regions if r.type == "WINDOW"), None)
                if region is not None:
                    best = (win, area, region, area.spaces.active, area.spaces.active.region_3d)
        if best is None:
            raise RuntimeError("no 3D viewport is open in Blender")
        return best

    def override(self):
        win, area, region, _space, _rv = self.viewport()
        return bpy.context.temp_override(window=win, area=area, region=region)

    # -------------------------------------------------------------- frames --
    def signature(self):
        """What a frame depends on besides scene edits (those set `dirty`)."""
        win, _area, region, space, rv = self.viewport()
        ob = win.view_layer.objects.active
        return (region.width, region.height, self.size, win.scene.frame_current, ob.mode if ob else "",
                space.shading.type, space.shading.show_xray, space.overlay.show_overlays, rv.view_perspective,
                tuple(round(v, 5) for row in rv.view_matrix for v in row), round(rv.view_distance, 5))

    def grab(self, size):
        import gpu
        import numpy as np
        win, _area, region, space, rv = self.viewport()
        scale = min(1.0, size / max(region.width, region.height)) if size else 1.0
        w, h = max(16, int(region.width * scale)), max(16, int(region.height * scale))
        if self.offscreen is None or (self.offscreen.width, self.offscreen.height) != (w, h):
            if self.offscreen is not None:
                self.offscreen.free()
            self.offscreen = gpu.types.GPUOffScreen(w, h)
        with self.override():
            self.offscreen.draw_view3d(win.scene, win.view_layer, space, region, rv.view_matrix, rv.window_matrix,
                                       do_color_management=True)
        buf = self.offscreen.texture_color.read()
        buf.dimensions = w * h * 4
        rgba = np.array(buf, dtype=np.uint8).reshape(h, w, 4)
        return np.ascontiguousarray(rgba[::-1, :, :3])

    def tick(self):
        """Called often from a timer; draws at most one frame."""
        state = self.state()
        if state != self.last_state:
            self.last_state = state
            self.send_json({"op": "state", **state})
        if self.credit <= 0:
            return
        sig = self.signature()
        if not self.dirty and sig == self.last_sig:
            return
        self.last_sig, self.dirty = sig, False
        self.credit -= 1
        self.encoder.jobs.put((self.grab(self.size), self.quality, LIVE))

    # --------------------------------------------------------------- state --
    def state(self):
        try:
            win, _area, region, space, rv = self.viewport()
        except RuntimeError as exc:
            return {"error": str(exc)}
        ob = win.view_layer.objects.active
        scene = win.scene
        out = {
            "error": None,
            "scene": scene.name,
            "file": os.path.basename(bpy.data.filepath) or "untitled",
            "object": ob.name if ob else None,
            "object_type": ob.type if ob else None,
            "mode": ob.mode if ob else "OBJECT",
            "modes": self.modes_of(ob),
            "select_mode": [m for m, on in zip(("VERT", "EDGE", "FACE"), scene.tool_settings.mesh_select_mode) if on],
            "shading": space.shading.type,
            "xray": bool(space.shading.show_xray),
            "overlays": bool(space.overlay.show_overlays),
            "perspective": rv.view_perspective,
            "aspect": round(region.width / max(1, region.height), 4),
            "frame": scene.frame_current,
            "frame_start": scene.frame_start,
            "frame_end": scene.frame_end,
            # Cycles paints its viewport itself; an off-screen redraw can't show it.
            "cycles": space.shading.type == "RENDERED" and scene.render.engine == "CYCLES",
        }
        out["selection"] = self.selection_label(ob)
        out.update(input_state(), transform=self.transform_label())
        return out

    @staticmethod
    def modes_of(ob):
        if ob is None:
            return ["OBJECT"]
        return ["OBJECT"] + {
            "MESH": ["EDIT", "SCULPT", "WEIGHT_PAINT", "VERTEX_PAINT", "TEXTURE_PAINT"],
            "ARMATURE": ["EDIT", "POSE"],
            "CURVES": ["EDIT", "SCULPT_CURVES"],
            "CURVE": ["EDIT"], "SURFACE": ["EDIT"], "FONT": ["EDIT"], "META": ["EDIT"], "LATTICE": ["EDIT"],
        }.get(ob.type, [])

    @staticmethod
    def selection_label(ob):
        """Cheap enough for every tick: Blender keeps these counts itself."""
        if ob is not None and ob.mode == "EDIT" and ob.type == "MESH":
            v, e, f = ob.data.count_selected_items()
            return f"{v} v · {e} e · {f} f"
        if ob is not None and ob.mode == "POSE":
            names = [b.name for b in bpy.context.selected_pose_bones or []] if hasattr(bpy.context, "selected_pose_bones") else []
            return ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
        names = [o.name for o in bpy.context.view_layer.objects if o.select_get()]
        return ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")

    def describe(self):
        """What the person is pointing at, for an agent to act on."""
        win, _area, region, space, rv = self.viewport()
        ob = win.view_layer.objects.active
        eye = rv.view_matrix.inverted()
        out = {
            "app": "blender", "blender": bpy.app.version_string, "file": bpy.data.filepath or "(not saved)",
            "scene": win.scene.name, "frame": win.scene.frame_current,
            "active_object": ob.name if ob else None, "mode": ob.mode if ob else "OBJECT",
            "selected_objects": [o.name for o in win.view_layer.objects if o.select_get()][:50],
            "view": {
                "eye": [round(v, 4) for v in eye.translation],
                "looking_at": [round(v, 4) for v in rv.view_location],
                "direction": [round(v, 4) for v in (eye.to_3x3() @ Vector((0, 0, -1)))],
                "distance": round(rv.view_distance, 4), "perspective": rv.view_perspective, "lens": space.lens,
                "shading": space.shading.type,
            },
        }
        if ob is None:
            return out
        if ob.mode == "EDIT" and ob.type == "MESH":
            import bmesh
            bm = bmesh.from_edit_mesh(ob.data)
            groups = {g.index: g.name for g in ob.vertex_groups}
            deform = bm.verts.layers.deform.active
            low, high = Vector((math.inf,) * 3), Vector((-math.inf,) * 3)
            seen, verts, count = {}, [], 0
            bm.verts.index_update()
            for v in bm.verts:
                if not v.select:
                    continue
                count += 1
                if len(verts) < MAX_INDICES:
                    verts.append(v.index)
                co = ob.matrix_world @ v.co
                low = Vector(map(min, low, co))
                high = Vector(map(max, high, co))
                if deform is not None:
                    for g in v[deform].keys():
                        seen[g] = seen.get(g, 0) + 1
            bm.faces.index_update()
            sel = {"vertices": count, "faces": ob.data.count_selected_items()[2], "vertex_indices": verts,
                   "face_indices": [f.index for _, f in zip(range(MAX_INDICES), (f for f in bm.faces if f.select))],
                   "indices_truncated": count > len(verts)}
            if count:
                sel["world_bounds"] = [[round(x, 4) for x in low], [round(x, 4) for x in high]]
                sel["vertex_groups"] = [groups.get(g, "?") for g, _ in sorted(seen.items(), key=lambda kv: -kv[1])[:8]]
            out["selection"] = sel
        elif ob.mode == "POSE":
            bones = [b for b in ob.pose.bones if getattr(b, "select", False) or getattr(b.bone, "select", False)]
            out["selection"] = {"bones": [
                {"name": b.name, "head": [round(x, 4) for x in ob.matrix_world @ b.head],
                 "tail": [round(x, 4) for x in ob.matrix_world @ b.tail]} for b in bones[:50]]}
        elif ob.mode == "WEIGHT_PAINT" and ob.vertex_groups.active:
            out["active_vertex_group"] = ob.vertex_groups.active.name
        return out

    # ------------------------------------------------------------ commands --
    def handle(self, msg):
        self.last_seen = time.time()
        op = str(msg.get("op"))
        fn = getattr(self, f"do_{op}", None)
        if fn is None:
            return self.send_json({"op": "error", "message": f"unknown command {op}"})
        try:
            fn(msg)
        except Exception as exc:  # noqa: BLE001 -- "nothing to select in this mode" is an answer, not a crash
            self.send_json({"op": "error", "message": str(exc).replace("Error: ", "").strip()})
        self.dirty = self.dirty or op not in ("frame", "context", "still", "quality")

    def do_start(self, msg):
        self.do_quality(msg)
        self.credit, self.dirty, self.last_state = 2, True, None

    def do_frame(self, _msg):
        self.credit = min(2, self.credit + 1)

    def do_quality(self, msg):
        self.size = max(240, min(2400, int(msg.get("size") or self.size)))
        self.quality = max(30, min(95, int(msg.get("quality") or self.quality)))

    def do_still(self, _msg):
        """One sharp frame plus what was selected at that very moment."""
        self.send_json({"op": "context", "context": self.describe()})
        self.encoder.jobs.put((self.grab(2000), 92, STILL))

    def do_context(self, _msg):
        self.send_json({"op": "context", "context": self.describe()})

    def _free_view(self):
        rv = self.viewport()[4]
        if rv.view_perspective == "CAMERA":
            rv.view_perspective = "PERSP"
        return rv

    def do_orbit(self, msg):
        """dx/dy: drag as a fraction of the picture. Turntable, like the default."""
        rv = self._free_view()
        turn = Quaternion((0, 0, 1), -float(msg["dx"]) * math.pi * 1.5)
        tilt = Quaternion((1, 0, 0), -float(msg["dy"]) * math.pi * 1.5)
        rv.view_rotation = (turn @ rv.view_rotation @ tilt).normalized()
        rv.update()

    def do_move(self, msg):
        """Two fingers: dx/dy as fractions of the picture, zoom as a factor."""
        from bpy_extras.view3d_utils import region_2d_to_location_3d
        _win, _area, region, _space, rv = self.viewport()
        self._free_view()
        w, h = region.width, region.height
        pivot = rv.view_location.copy()
        a = region_2d_to_location_3d(region, rv, (w / 2, h / 2), pivot)
        b = region_2d_to_location_3d(region, rv, (w / 2 + float(msg.get("dx", 0)) * w, h / 2 - float(msg.get("dy", 0)) * h), pivot)
        rv.view_location = pivot - (b - a)
        rv.view_distance = max(1e-4, min(1e6, rv.view_distance / max(0.05, float(msg.get("zoom", 1)))))
        rv.update()

    def do_axis(self, msg):
        with self.override():
            bpy.ops.view3d.view_axis(type=msg["axis"])

    def do_focus(self, _msg):
        with self.override():
            bpy.ops.view3d.view_selected()

    def do_view_all(self, _msg):
        with self.override():
            bpy.ops.view3d.view_all()

    def do_shading(self, msg):
        if msg["value"] in SHADINGS:
            self.viewport()[3].shading.type = msg["value"]

    def do_xray(self, msg):
        self.viewport()[3].shading.show_xray = bool(msg["value"])

    def do_overlays(self, msg):
        self.viewport()[3].overlay.show_overlays = bool(msg["value"])

    def do_time(self, msg):
        self.viewport()[0].scene.frame_set(int(msg["frame"]))

    def do_mode(self, msg):
        if msg["value"] not in MODES:
            raise ValueError("unknown mode")
        with self.override():
            bpy.ops.object.mode_set(mode=msg["value"])
            bpy.ops.ed.undo_push(message="Mode from the phone")

    def do_select_mode(self, msg):
        with self.override():
            if bpy.context.mode != "EDIT_MESH":
                bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.select_mode(type=msg["value"])

    def _pixel(self, x, y):
        region = self.viewport()[2]
        return (max(0, min(region.width - 1, round(float(x) * region.width))),
                max(0, min(region.height - 1, round((1 - float(y)) * region.height))))

    def do_pick(self, msg):
        how = msg.get("how", "set")
        with self.override():
            bpy.ops.view3d.select(location=self._pixel(msg["x"], msg["y"]), extend=how == "add", deselect=how == "sub",
                                  deselect_all=how == "set")
            bpy.ops.ed.undo_push(message="Select from the phone")

    def do_lasso(self, msg):
        points = [self._pixel(x, y) for x, y in msg["points"][:1000]]
        if len(points) < 3:
            return
        path = [{"name": "", "loc": p, "time": 0.0} for p in points]
        how = msg.get("how", "set")
        with self.override():
            if bpy.context.mode == "SCULPT":  # sculpting has a mask instead of a selection
                if how == "set":
                    bpy.ops.paint.mask_flood_fill(mode="VALUE", value=0)
                bpy.ops.paint.mask_lasso_gesture(path=path, mode="VALUE", value=0.0 if how == "sub" else 1.0)
            else:
                bpy.ops.view3d.select_lasso(path=path, mode={"set": "SET", "add": "ADD", "sub": "SUB"}[how])
            bpy.ops.ed.undo_push(message="Lasso from the phone")

    def do_select(self, msg):
        """all / none / invert / more / less / linked, in whatever mode is on."""
        what = msg["value"]
        with self.override():
            mode = bpy.context.mode
            if mode == "SCULPT":
                if what == "none":
                    bpy.ops.paint.mask_flood_fill(mode="VALUE", value=0)
                elif what == "all":
                    bpy.ops.paint.mask_flood_fill(mode="VALUE", value=1)
                elif what == "invert":
                    bpy.ops.paint.mask_flood_fill(mode="INVERT")
                else:
                    raise RuntimeError("not available in Sculpt mode")
            else:
                group = {"OBJECT": bpy.ops.object, "EDIT_MESH": bpy.ops.mesh, "EDIT_ARMATURE": bpy.ops.armature,
                         "POSE": bpy.ops.pose, "EDIT_CURVE": bpy.ops.curve, "EDIT_CURVES": bpy.ops.curves}.get(mode)
                if group is None:
                    raise RuntimeError("nothing to select in this mode")
                if what in ("all", "none", "invert"):
                    group.select_all(action={"all": "SELECT", "none": "DESELECT", "invert": "INVERT"}[what])
                elif mode == "EDIT_MESH" and what in ("more", "less", "linked"):
                    {"more": group.select_more, "less": group.select_less, "linked": group.select_linked}[what]()
                else:
                    raise RuntimeError("only for a mesh in Edit mode")
            bpy.ops.ed.undo_push(message="Select from the phone")

    def do_keep(self, _msg):
        """Save the picked vertices as a vertex group, so they stay findable
        after the selection changes."""
        with self.override():
            if bpy.context.mode != "EDIT_MESH":
                raise RuntimeError("only for a mesh in Edit mode")
            ob = bpy.context.edit_object
            group = ob.vertex_groups.get(SELECTION_GROUP) or ob.vertex_groups.new(name=SELECTION_GROUP)
            import bmesh
            bm = bmesh.from_edit_mesh(ob.data)
            layer = bm.verts.layers.deform.verify()
            for v in bm.verts:
                if v.select:
                    v[layer][group.index] = 1.0
                elif group.index in v[layer]:
                    del v[layer][group.index]
            bmesh.update_edit_mesh(ob.data, loop_triangles=False, destructive=False)
            bpy.ops.ed.undo_push(message="Keep selection")
        self.send_json({"op": "note", "message": f"{ob.name}: {SELECTION_GROUP}"})

    def do_undo(self, _msg):
        with self.override():
            bpy.ops.ed.undo()

    def do_redo(self, _msg):
        with self.override():
            bpy.ops.ed.redo()


# One viewer at a time: the page that opened last wins (the server enforces it).
_view = None


@bpy.app.handlers.persistent
def _scene_changed(*_args):
    if _view is not None:
        _view.dirty = True


def _tick():
    global _view
    if _view is None:
        return None
    if time.time() - _view.last_seen > 30:  # the page went away without saying so
        stop()
        return None
    try:
        _view.tick()
    except Exception as exc:  # noqa: BLE001 -- e.g. no viewport while a file is loading
        print(f"[orchestrator] live view: {exc}")
        return 0.5
    return 0.015


def handle(msg, send_json, send_bytes):
    """Main thread. `msg` is one command from the page."""
    global _view
    if msg.get("op") == "stop":
        return stop()
    if bpy.app.background:
        return send_json({"op": "error", "message": "Blender runs without a window"})
    if _view is None:
        _view = LiveView(send_json, send_bytes)
        for handlers in (bpy.app.handlers.depsgraph_update_post, bpy.app.handlers.frame_change_post,
                         bpy.app.handlers.undo_post, bpy.app.handlers.redo_post, bpy.app.handlers.load_post):
            if _scene_changed not in handlers:
                handlers.append(_scene_changed)
        bpy.app.timers.register(_tick, persistent=True)
    _view.handle(msg)


def stop():
    global _view
    view, _view = _view, None
    if view is not None:
        view.close()
    for handlers in (bpy.app.handlers.depsgraph_update_post, bpy.app.handlers.frame_change_post,
                     bpy.app.handlers.undo_post, bpy.app.handlers.redo_post, bpy.app.handlers.load_post):
        if _scene_changed in handlers:
            handlers.remove(_scene_changed)


def active():
    return _view is not None
