"""Mouse and keyboard of the live view, the way Blender itself takes them.

Real input can't be put into a running Blender (`Window.event_simulate` needs a
start-up flag that switches the person's own mouse off), so:
- turning, panning and zooming repeat Blender's own arithmetic (its
  view3d_navigate_*.cc) with the person's own Preferences > Navigation;
- a key is looked up in the person's own keymap, and the operator found there is
  run. Only those in RUN: many others open a menu or wait for the mouse, which
  can't be shown from here, and nothing here may close or overwrite the file;
- G / R / S follow the mouse through the ordinary transform operators, by steps.
"""
import math

import bpy
from bpy_extras.view3d_utils import location_3d_to_region_2d, region_2d_to_location_3d
from mathutils import Matrix, Quaternion, Vector
from mathutils.geometry import intersect_line_line, intersect_line_plane, intersect_point_line

KEYMAPS = {
    "OBJECT": "Object Mode", "EDIT_MESH": "Mesh", "EDIT_ARMATURE": "Armature", "EDIT_CURVE": "Curve", "EDIT_SURFACE": "Curve",
    "EDIT_CURVES": "Curves", "POSE": "Pose", "SCULPT": "Sculpt", "PAINT_WEIGHT": "Weight Paint", "PAINT_VERTEX": "Vertex Paint",
    "PAINT_TEXTURE": "Image Paint", "SCULPT_CURVES": "Sculpt Curves",
}
RUN = {f"{group}.{name}" for group, names in {
    "object": "select_all mode_set posemode_toggle hide_view_set hide_view_clear delete select_more select_less "
              "location_clear rotation_clear scale_clear origin_clear shade_smooth shade_flat",
    "mesh": "select_all select_more select_less select_linked select_mode hide reveal normals_make_consistent edge_face_add",
    "pose": "select_all hide reveal loc_clear rot_clear scale_clear select_parent select_linked",
    "armature": "select_all hide reveal select_more select_less select_linked",
    "curve": "select_all hide reveal select_more select_less select_linked",
    "curves": "select_all select_more select_less select_linked",
    "paint": "face_select_all vert_select_all face_select_hide face_vert_reveal",
    "view3d": "view_axis view_orbit view_pan view_roll view_persportho view_camera view_selected view_all view_center_camera "
              "view_center_lock localview localview_remove_from toggle_xray toggle_shading zoom dolly",
    "screen": "animation_play frame_offset frame_jump keyframe_jump",
    "ed": "undo redo",
    "wm": "context_toggle",
}.items() for name in names.split()}
TRANSFORM = {"transform.translate": "G", "transform.rotate": "R", "transform.resize": "S"}
DUPLICATE = {"object.duplicate_move": "object.duplicate", "mesh.duplicate_move": "mesh.duplicate",
             "armature.duplicate_move": "armature.duplicate", "curve.duplicate_move": "curve.duplicate"}
NUMBERS = {**{n: str(i) for i, n in enumerate("ZERO ONE TWO THREE FOUR FIVE SIX SEVEN EIGHT NINE".split())},
           **{f"NUMPAD_{i}": str(i) for i in range(10)}, "PERIOD": ".", "NUMPAD_PERIOD": "."}


def run(name, **props):
    group, op = name.split(".")
    return getattr(getattr(bpy.ops, group), op)("EXEC_DEFAULT", True, **props)


def prefs():
    return bpy.context.preferences.inputs


def input_state():
    """What the page has to know about this Blender's mouse."""
    own = getattr(bpy.context.window_manager.keyconfigs.active, "preferences", None)
    return {"select_mouse": getattr(own, "select_mouse", "LEFT"), "emulate_mmb": bool(prefs().use_mouse_emulate_3_button)}


def _screen_distance(spot, a, b):
    """From a pixel to an edge, in pixels."""
    region, rv = bpy.context.region, bpy.context.region_data
    a, b, p = location_3d_to_region_2d(region, rv, a), location_3d_to_region_2d(region, rv, b), Vector(spot)
    if a is None or b is None:
        return 0.0  # partly behind the viewer
    along = intersect_point_line(p, a, b)[1] if (b - a).length > 1e-6 else 0
    return (p - a.lerp(b, max(0, min(1, along)))).length


def selection_center():
    """The median of what is selected, None if nothing is."""
    ob, mode = bpy.context.active_object, bpy.context.mode
    if mode == "EDIT_MESH":
        import bmesh
        points = [ob.matrix_world @ v.co for v in bmesh.from_edit_mesh(ob.data).verts if v.select]
    elif mode == "POSE":
        points = [ob.matrix_world @ b.head for b in bpy.context.selected_pose_bones or []]
    elif mode == "EDIT_ARMATURE":
        points = [ob.matrix_world @ p for b in ob.data.edit_bones for p, on in ((b.head, b.select_head), (b.tail, b.select_tail)) if on]
    elif mode == "OBJECT":
        points = [o.matrix_world.translation for o in bpy.context.selected_objects]
    else:
        points = [ob.matrix_world.translation] if ob else []
    return sum(points, Vector()) / len(points) if points else None


class Input:
    """The part of LiveView (live_view.py) that takes the mouse and the keys.
    x, y: a place in the picture, 0..1 from the top left."""

    drag = None
    transform = None

    def _at(self, msg):
        region = self.viewport()[2]
        return Vector((float(msg["x"]) * region.width, (1 - float(msg["y"])) * region.height))

    def _under(self, xy):
        """The surface point under the mouse, None on the background."""
        _win, _area, region, _space, rv = self.viewport()
        self.grab(self.size)
        off = self.offscreen
        x, y = int(xy.x * off.width / region.width), int(xy.y * off.height / region.height)
        if not (0 <= x < off.width and 0 <= y < off.height):
            return None
        import gpu
        with off.bind():
            depth = gpu.state.active_framebuffer_get().read_depth(x, y, 1, 1).to_list()[0][0]
        if depth >= 1.0:
            return None
        p = rv.perspective_matrix.inverted() @ Vector((2 * xy.x / region.width - 1, 2 * xy.y / region.height - 1, 2 * depth - 1, 1))
        return p.xyz / p.w

    # --------------------------------------------------------- navigation --
    def do_nav_start(self, msg):
        """kind: orbit | pan | zoom, as with the middle button."""
        _win, _area, region, space, rv = self.viewport()
        inputs, kind, xy = prefs(), msg["kind"], self._at(msg)
        if kind == "orbit" and rv.view_perspective == "CAMERA":  # go on from where the camera is
            cam = (space.camera or bpy.context.scene.camera).matrix_world
            ahead = cam.to_quaternion() @ Vector((0, 0, -1))
            away = (rv.view_location - cam.translation).dot(ahead)
            rv.view_perspective = "PERSP"
            rv.view_rotation = cam.to_quaternion()
            rv.view_distance = away if away > 1e-6 else 1.0
            rv.view_location = cam.translation + ahead * rv.view_distance
            rv.update()
        if kind == "orbit" and rv.is_orthographic_side_view:
            rv.is_orthographic_side_view = False
            if inputs.use_auto_perspective:
                rv.view_perspective = "PERSP"
            rv.update()
        pivot = None
        if kind == "orbit" and inputs.use_rotate_around_active:
            with self.override():
                pivot = selection_center()
        if pivot is None and inputs.use_mouse_depth_navigate and rv.view_perspective != "CAMERA":
            pivot = self._under(xy)
            if pivot is not None and rv.view_perspective == "PERSP":
                # Zooming and panning then go at the speed right for that surface.
                eye = rv.view_matrix.inverted().translation
                ahead = rv.view_rotation @ Vector((0, 0, -1))
                rv.view_distance = max(1e-4, (pivot - eye).dot(ahead))
                rv.view_location = eye + ahead * rv.view_distance
                rv.update()
        up = rv.view_rotation @ Vector((0, 1, 0))
        self.drag = {"kind": kind, "start": xy, "last": xy, "pivot": pivot, "turned": rv.view_rotation.copy(), "reverse": -1 if up.z < 0 else 1,
                     "distance": rv.view_distance, "zoom": rv.view_camera_zoom}

    def do_nav(self, msg):
        """px, py: how far the mouse went since the last one, in screen pixels of
        a 100% display (turning goes by that, whatever size the picture has)."""
        if self.drag is None:
            return
        _win, _area, region, _space, rv = self.viewport()
        d, xy = self.drag, self._at(msg)
        if d["kind"] == "orbit":
            self._orbit(rv, region, d, xy, float(msg["px"]), -float(msg["py"]))
        elif d["kind"] == "pan":
            self._pan(rv, region, d, xy)
        else:
            self._zoom_drag(rv, region, d, xy)
        rv.update()
        d["last"] = xy

    def do_nav_end(self, _msg):
        self.drag = None

    def do_center(self, msg):
        """Alt + middle click: what is under the mouse becomes the middle."""
        _win, _area, region, _space, rv = self.viewport()
        xy = self._at(msg)
        rv.view_location = self._under(xy) or region_2d_to_location_3d(region, rv, xy, rv.view_location)
        rv.update()

    def do_snap(self, msg):
        """Alt + middle button flicked to a side: the nearest straight view there."""
        with self.override():
            bpy.ops.view3d.view_axis(type=msg["axis"], relative=True)

    @staticmethod
    def _orbit(rv, region, d, xy, dx, dy):
        inputs, before = prefs(), rv.view_rotation.copy()
        if inputs.view_rotate_method == "TRACKBALL":
            size = Vector((region.width, region.height))

            def ball(p):
                q = (p - size / 2) / (min(size) / 2)
                far = 1.1 / math.sqrt(2)
                return Vector((q.x, q.y, math.sqrt(1.1 ** 2 - q.length_squared) if q.length < far else far * far / q.length))
            a, b = ball(d["start"]), ball(xy)  # from where it began, not by steps
            axis = a.cross(b)
            if axis.length < 1e-9:
                return
            angle = (b - a).length / 2.2 * math.pi * inputs.view_rotate_sensitivity_trackball
            after = d["turned"] @ Quaternion(axis, -angle)
        else:
            step = inputs.view_rotate_sensitivity_turntable  # Blender divides by the UI scale, px already is
            back, right, up = before @ Vector((0, 0, 1)), before @ Vector((1, 0, 0)), Vector((0, 0, 1))
            axis = up.cross(back)
            if axis.length_squared > 0.001:
                if axis.dot(right) < 0:
                    axis.negate()
                level = (abs(up.angle(back) / math.pi - 0.5) * 2) ** 2
                axis = axis.lerp(right, level)
            else:
                axis = right
            after = Quaternion(up, -step * d["reverse"] * dx) @ Quaternion(axis.normalized(), step * dy) @ before
        rv.view_rotation = after.normalized()
        if d["pivot"] is not None:
            rv.view_location = d["pivot"] + (after @ before.inverted()) @ (rv.view_location - d["pivot"])

    def _pan(self, rv, region, d, xy):
        if rv.view_perspective == "CAMERA":
            zoom = (rv.view_camera_zoom / 50 + math.sqrt(2)) ** 2 / 2
            off, move = rv.view_camera_offset, xy - d["last"]
            rv.view_camera_offset = (off[0] - move.x / (region.width * zoom), off[1] - move.y / (region.height * zoom))
            return
        at = d["pivot"] or rv.view_location
        rv.view_location = rv.view_location + region_2d_to_location_3d(region, rv, d["last"], at) - region_2d_to_location_3d(region, rv, xy, at)

    @staticmethod
    def _zoom_drag(rv, region, d, xy):
        inputs, ui = prefs(), bpy.context.preferences.system.ui_scale
        camera = rv.view_perspective == "CAMERA"
        if inputs.view_zoom_method == "SCALE":
            middle, flip = Vector((region.width, region.height)) / 2, camera
            was, now = (5 * ui + (p - middle).length / ui for p in (d["start"], xy))
        else:  # DOLLY; CONTINUE goes on by itself with the mouse held still, which a page can't time well
            i, size = (0, region.width) if inputs.view_zoom_axis == "HORIZONTAL" else (1, region.height)
            was, now = (5 * ui + (size - 1 - p[i]) / ui for p in (d["start"], xy))
            flip = camera != inputs.invert_mouse_zoom
        if flip:
            was, now = now, was
        factor = was / max(1, now) if inputs.view_zoom_method == "SCALE" else max(0.02, 2 * (now / max(1, was) - 1) + 1)
        if camera:
            old = (rv.view_camera_zoom / 50 + math.sqrt(2)) ** 2 / 2
            rv.view_camera_zoom = max(-30, min(600, ((d["zoom"] / 50 + math.sqrt(2)) * math.sqrt(factor) - math.sqrt(2)) * 50))
            new = (rv.view_camera_zoom / 50 + math.sqrt(2)) ** 2 / 2
            if inputs.use_zoom_to_mouse:
                off = [rv.view_camera_offset[i] + (d["start"][i] / n - 0.5 + rv.view_camera_offset[i] * old) * (new / old - 1) / new
                       for i, n in enumerate((region.width, region.height))]
                rv.view_camera_offset = [max(-1, min(1, v)) for v in off]
            return
        distance = max(1e-4, min(1e6, d["distance"] * factor))
        if inputs.use_zoom_to_mouse:  # what is under the mouse stays there
            at = region_2d_to_location_3d(region, rv, d["start"], rv.view_location)
            rv.view_location = at + (rv.view_location - at) * (distance / rv.view_distance)
        rv.view_distance = distance

    def do_wheel(self, msg):
        """One notch. Up is away from the person."""
        up = bool(msg["up"]) != prefs().invert_zoom_wheel
        with self.override():
            if msg.get("alt"):
                scene = bpy.context.scene
                scene.frame_set(scene.frame_current + (-1 if up else 1))
            elif msg.get("shift"):
                bpy.ops.view3d.view_pan(type="PANUP" if up else "PANDOWN")
            elif msg.get("ctrl"):
                bpy.ops.view3d.view_pan(type="PANRIGHT" if up else "PANLEFT")
            else:
                region, xy = self.viewport()[2], self._at(msg)
                bpy.ops.view3d.zoom(delta=1 if up else -1, mx=int(region.x + xy.x), my=int(region.y + xy.y), use_cursor_init=True)

    # ---------------------------------------------------------- selection --
    def do_click(self, msg):
        """The select button, with the keys held."""
        shift, ctrl, alt = (bool(msg.get(k)) for k in ("shift", "ctrl", "alt"))
        spot = self._pixel(msg["x"], msg["y"])
        with self.override():
            if alt and bpy.context.mode == "EDIT_MESH":
                self._select_loop(spot, ring=ctrl, keep=shift)
            elif shift:
                bpy.ops.view3d.select(location=spot, toggle=True)
            else:
                bpy.ops.view3d.select(location=spot, deselect_all=True)
            bpy.ops.ed.undo_push(message="Select")

    @staticmethod
    def _select_loop(spot, ring, keep):
        """Alt+click. Blender's own operator reads the real mouse, so: take the
        edge under the mouse and grow it, then return to the select mode it was."""
        import bmesh
        tools, ob = bpy.context.scene.tool_settings, bpy.context.edit_object
        me, kinds = ob.data, ("verts", "edges", "faces")
        mode, faces = tuple(tools.mesh_select_mode), tools.mesh_select_mode[2] and not any(tools.mesh_select_mode[:2])
        bm = bmesh.from_edit_mesh(me)
        for k in kinds:
            getattr(bm, k).index_update()
        before = {k: [e.index for e in getattr(bm, k) if e.select] for k in kinds}
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.view3d.select(location=spot, deselect_all=True)
        hit = next((e for e in bmesh.from_edit_mesh(me).edges if e.select), None)
        # Blender's own reaches 50 px for a loop, 75 for an ordinary click.
        found = hit is not None and _screen_distance(spot, *(ob.matrix_world @ v.co for v in hit.verts)) < 50 * bpy.context.preferences.system.pixel_size
        if not found:
            bpy.ops.mesh.select_all(action="DESELECT")
        elif "select_edge_loop_multi" in dir(bpy.ops.mesh):  # 5.3 split the older operator in two
            (bpy.ops.mesh.select_edge_ring_multi if ring or faces else bpy.ops.mesh.select_edge_loop_multi)()
        else:
            bpy.ops.mesh.loop_multi_select(ring=ring or faces)
        if faces:
            bpy.ops.mesh.select_mode(type="FACE", use_expand=True)
        tools.mesh_select_mode = mode
        bm = bmesh.from_edit_mesh(me)
        for k, on in before.items() if keep or not found else ():
            elements = getattr(bm, k)
            elements.ensure_lookup_table()
            for i in on:
                elements[i].select = True
        bmesh.update_edit_mesh(me, loop_triangles=False, destructive=False)

    def do_box(self, msg):
        (ax, ay), (bx, by) = (self._pixel(x, y) for x, y in msg["points"])
        mode = {(False, False): "SET", (True, False): "ADD", (False, True): "SUB", (True, True): "AND"}[bool(msg.get("shift")), bool(msg.get("ctrl"))]
        with self.override():
            if not bpy.ops.view3d.select_box.poll() or bpy.context.mode in ("SCULPT", "SCULPT_CURVES", "PAINT_TEXTURE"):
                raise RuntimeError("Brush strokes can't be made from here. Use the lasso for a mask.")
            bpy.ops.view3d.select_box(xmin=min(ax, bx), xmax=max(ax, bx), ymin=min(ay, by), ymax=max(ay, by), wait_for_input=False, mode=mode)
            bpy.ops.ed.undo_push(message="Box Select")

    def do_cursor(self, msg):
        """Shift + right button: the 3D cursor."""
        _win, _area, region, _space, rv = self.viewport()
        xy, scene = self._at(msg), bpy.context.scene
        scene.cursor.location = self._under(xy) or region_2d_to_location_3d(region, rv, xy, scene.cursor.location)

    # --------------------------------------------------------------- keys --
    def do_key(self, msg):
        if self.transform is not None:
            return self._transform_key(msg)
        held = {k: bool(msg.get(k)) for k in ("shift", "ctrl", "alt")}
        with self.override():
            configs = bpy.context.window_manager.keyconfigs
            names = [KEYMAPS.get(bpy.context.mode), "Object Non-modal", "3D View Generic", "3D View", "Frames", "Screen", "Window"]
            other = None
            for name in names:
                keymap = configs.user.keymaps.get(name) if name else None
                for item in keymap.keymap_items if keymap else ():
                    if (not item.active or item.type != msg["key"] or item.value not in ("PRESS", "CLICK", "ANY") or item.oskey == 1
                            or item.key_modifier != "NONE"
                            or not (item.any or all(int(getattr(item, k)) in (-1, int(on)) for k, on in held.items()))):
                        continue
                    op = item.idname
                    group, _, short = op.partition(".")
                    if not getattr(getattr(bpy.ops, group), short).poll():
                        continue
                    if op not in RUN and op not in TRANSFORM and op not in DUPLICATE:
                        other = item.name or op
                        break  # Blender would do this one: don't fall through to another meaning of the key
                    if op in DUPLICATE:
                        run(DUPLICATE[op])
                        return self._transform_start("G", msg)
                    if op in TRANSFORM:
                        return self._transform_start(TRANSFORM[op], msg)
                    props = {p.identifier: getattr(item.properties, p.identifier) for p in item.properties.bl_rna.properties
                             if p.identifier != "rna_type" and p.type != "POINTER" and item.properties.is_property_set(p.identifier)}
                    run(op, **props)
                    return None
                if other:
                    break
        if other:
            self.send_json({"op": "unsupported", "name": other})

    # ---------------------------------------------------------- transform --
    def _transform_start(self, kind, msg):
        _win, _area, region, _space, rv = self.viewport()
        center = selection_center()
        if center is None or bpy.context.mode not in ("OBJECT", "POSE", "EDIT_MESH", "EDIT_ARMATURE"):
            raise RuntimeError("nothing selected to transform")
        middle = location_3d_to_region_2d(region, rv, center)
        if middle is None:
            raise RuntimeError("the selection is behind the view")
        ob, mode = bpy.context.active_object, bpy.context.mode
        moving = {"OBJECT": bpy.context.selected_objects, "POSE": bpy.context.selected_pose_bones}.get(mode)
        xy = self._at(msg)
        self.transform = {"kind": kind, "center": center, "middle": middle, "start": xy, "mouse": xy.copy(), "last": xy, "typed": "",
                          "axis": None, "plane": False, "local": False, "done": Vector() if kind == "G" else 0.0 if kind == "R" else 1.0,
                          "own": ob.matrix_world.to_3x3().normalized() if ob else Matrix.Identity(3),
                          "before": [(o, o.matrix_basis.copy()) for o in moving] if moving is not None else None}

    def do_hover(self, msg):
        """The mouse moved with no button held: only a transform cares."""
        t = self.transform
        if t is None:
            return
        xy = self._at(msg)
        t["mouse"] += (xy - t["last"]) * (0.1 if msg.get("shift") else 1)
        t["last"] = xy
        with self.override():
            self._transform_apply()

    def do_confirm(self, _msg):
        t, self.transform = self.transform, None
        if t is not None:
            with self.override():
                bpy.ops.ed.undo_push(message={"G": "Move", "R": "Rotate", "S": "Resize"}[t["kind"]])

    def do_cancel(self, _msg):
        t, self.transform = self.transform, None
        if t is not None:
            with self.override():
                self._transform_back(t)

    @staticmethod
    def _transform_back(t):
        if t["before"] is not None:
            for o, matrix in t["before"]:
                o.matrix_basis = matrix
        else:
            bpy.ops.ed.undo_push(message="Cancelled")
            bpy.ops.ed.undo()

    def _transform_reset(self):
        """Back to the start, keeping what the mouse did: another axis or kind."""
        t = self.transform
        self._transform_back(t)
        t["done"] = Vector() if t["kind"] == "G" else 0.0 if t["kind"] == "R" else 1.0

    def _transform_key(self, msg):
        t, key = self.transform, msg["key"]
        if key == "ESC":
            return self.do_cancel(msg)
        if key in ("RET", "NUMPAD_ENTER", "SPACE"):
            return self.do_confirm(msg)
        with self.override():
            if key in "XYZ":
                axis, plane = "XYZ".index(key), bool(msg.get("shift")) and t["kind"] != "R"
                self._transform_reset()
                if (t["axis"], t["plane"]) != (axis, plane):
                    t.update(axis=axis, plane=plane, local=False)
                elif not t["local"]:
                    t["local"] = True
                else:
                    t.update(axis=None, plane=False, local=False)
            elif key in "GRS":
                self._transform_reset()
                t["kind"], t["typed"] = key, ""
                self._transform_reset()
            elif key in NUMBERS:
                t["typed"] += NUMBERS[key]
            elif key in ("MINUS", "NUMPAD_MINUS"):
                t["typed"] = t["typed"][1:] if t["typed"].startswith("-") else "-" + t["typed"]
            elif key == "BACK_SPACE":
                t["typed"] = t["typed"][:-1]
            else:
                return None
            self._transform_apply()

    def _transform_apply(self):
        """From what is applied already to where the mouse (or the number) says."""
        _win, _area, region, _space, rv = self.viewport()
        t = self.transform
        try:
            typed = float(t["typed"])
        except ValueError:
            typed = None
        axes = t["own"] if t["local"] else Matrix.Identity(3)
        axis = axes.col[t["axis"]] if t["axis"] is not None else None
        arm, first = t["mouse"] - t["middle"], t["start"] - t["middle"]
        if t["kind"] == "G":
            goal = self._goal(region, rv, t, axis, axes, typed)
            if (goal - t["done"]).length > 0:
                bpy.ops.transform.translate(value=goal - t["done"], orient_type="GLOBAL")
            t["done"] = goal
        elif t["kind"] == "R":
            view = rv.view_rotation @ Vector((0, 0, 1))
            around = axis if axis is not None else view
            if typed is not None:
                goal = math.radians(typed)
            else:
                step = Vector((1, 0)).angle_signed(first, 0) - Vector((1, 0)).angle_signed(arm, 0)
                goal = step if around.dot(view) >= 0 else -step
                goal += round((t["done"] - goal) / math.tau) * math.tau  # more than one turn
            if goal != t["done"]:
                self._rotate(around, goal - t["done"])
            t["done"] = goal
        else:
            goal = typed if typed is not None else arm.length / max(1.0, first.length) * (-1 if arm.dot(first) < 0 else 1)
            goal = goal if abs(goal) > 1e-4 else 1e-4
            f = goal / t["done"]
            on = [True] * 3 if axis is None else [(i == t["axis"]) != t["plane"] for i in range(3)]
            if t["before"] is not None:  # whole objects: from the start each time, or a turned one gets skewed bit by bit
                self._transform_back(t)
                bpy.context.view_layer.update()
                f = goal
            bpy.ops.transform.resize(value=[f if o else 1 for o in on], orient_type="LOCAL" if t["local"] else "GLOBAL",
                                     constraint_axis=on if axis is not None else (False,) * 3)
            t["done"] = goal

    @staticmethod
    def _goal(region, rv, t, axis, axes, typed):
        """Where to, as a world-space offset from the start."""
        if typed is not None:
            return (axis if axis is not None and not t["plane"] else axes.col[1 if t["axis"] == 0 else 0]) * typed
        free = region_2d_to_location_3d(region, rv, t["mouse"], t["center"]) - region_2d_to_location_3d(region, rv, t["start"], t["center"])
        if axis is None or free.length < 1e-9:
            return free
        # As Blender's transform_constraints.cc has it (planeProjection, axisProjection).
        back, eye = rv.view_rotation @ Vector((0, 0, 1)), rv.view_matrix.inverted().translation

        def sight(p):
            return (p - eye).normalized() if rv.is_perspective else back
        if t["plane"]:
            p = t["center"] + free
            hit = intersect_line_plane(p, p + sight(p), t["center"], axis)
            return hit - t["center"] if hit is not None else free - axis * free.dot(axis)
        angle = axis.angle(back)
        if min(angle, math.pi - angle) < math.radians(5):  # it points at the viewer: up and down is along it
            by = 2 * free.dot(rv.view_rotation @ Vector((0, 1, 0)))
            return axis * (-by * abs(by))
        side = sight(t["center"]).cross(axis)
        p = t["center"] + free - free.project(side)
        hits = intersect_line_line(t["center"], t["center"] + axis, p, p + sight(p))
        return hits[0] - t["center"] if hits else Vector()

    @staticmethod
    def _rotate(around, angle):
        turn = around.to_track_quat("Z", "Y").to_matrix()
        bpy.ops.transform.rotate(value=angle, orient_axis="Z", orient_type="GLOBAL", orient_matrix=turn,
                                 orient_matrix_type="GLOBAL", constraint_axis=(False, False, True))

    def transform_label(self):
        t = self.transform
        if t is None:
            return None
        axis = "" if t["axis"] is None else ("−" if t["plane"] else "") + "XYZ"[t["axis"]] + (" local" if t["local"] else "")
        now = t["done"].length if t["kind"] == "G" else math.degrees(t["done"]) if t["kind"] == "R" else t["done"]
        return {"kind": t["kind"], "axis": axis, "value": t["typed"] or f"{now:.3g}"}
