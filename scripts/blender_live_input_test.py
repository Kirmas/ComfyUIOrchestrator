"""Does the live view's mouse and keyboard do what Blender's own do?

The same movement is made twice: by simulated real input, which Blender's own
operators take, and through live_input.py; the results must be equal. Needs a
Blender with a window (Xvfb is enough):

    DISPLAY=:77 /opt/blender/blender --factory-startup --window-geometry 0 0 1000 700 \
      --enable-event-simulate --gpu-backend opengl --python scripts/blender_live_input_test.py

PART=0/4 ... 3/4 splits it into four to run at once, ONLY=text picks cases.
"""
import math, os, sys, traceback
from pathlib import Path

import bpy
from mathutils import Matrix, Quaternion, Vector

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend/app/bridge_plugins/blender"))
from orchestrator_bridge import live_input, live_view  # noqa: E402

notes, bad = [], []
view = live_view.LiveView(notes.append, lambda _b: None)
START = (0.45, 0.4)  # over the cube
P = bpy.context.preferences.inputs


def spot(x, y):
    region = view.viewport()[2]
    return round(region.x + x * region.width), round(region.y + (1 - y) * region.height)


def real(type_, value, at, **held):
    x, y = spot(*at)
    bpy.context.window_manager.windows[0].event_simulate(type_, value, x=x, y=y, **held)


def snap(x, y):
    """A place in the picture that is exactly on a pixel, so both sides get the same."""
    region, (px, py) = view.viewport()[2], spot(x, y)
    return (px - region.x) / region.width, 1 - (py - region.y) / region.height


def path(to, n=6):
    a, b = snap(*START), snap(*to)
    return [snap(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(n + 1)]


def look():
    rv = view.viewport()[4]
    m = rv.view_matrix
    return [v for row in m for v in row] + [rv.view_distance, *rv.view_camera_offset, rv.view_camera_zoom / 100, float(rv.view_perspective == "PERSP")]


def things():
    out = [v for o in sorted(bpy.data.objects, key=lambda o: o.name) for row in o.matrix_world for v in row]
    return out + [float(o.select_get()) for o in sorted(bpy.data.objects, key=lambda o: o.name)]


def mesh():
    import bmesh
    if bpy.context.mode != "EDIT_MESH":
        return [-1.0]
    bm = bmesh.from_edit_mesh(bpy.context.edit_object.data)
    return [float(e.select) for k in (bm.verts, bm.edges, bm.faces) for e in k] + [c for v in bm.verts for c in v.co]


def reset(setup):
    with view.override():
        view.drag = view.transform = None
        if bpy.context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        for o in list(bpy.data.objects):
            if o.name not in ("Grid", "Lamp", "Camera", "Other"):
                bpy.data.objects.remove(o)
        for name, at in (("Grid", (0, 0, 0)), ("Other", (3, 1, 0))):
            if name in bpy.data.objects:
                bpy.data.objects.remove(bpy.data.objects[name])
            bpy.ops.mesh.primitive_grid_add(x_subdivisions=6, y_subdivisions=6, size=3, location=at)
            bpy.context.object.name = name
        ob = bpy.data.objects["Grid"]
        ob.rotation_euler = (0.2, 0.1, 0.3)
        bpy.ops.object.select_all(action="DESELECT")
        ob.select_set(True)
        bpy.context.view_layer.objects.active = ob
        bpy.context.scene.tool_settings.mesh_select_mode = (True, False, False)
        rv = view.viewport()[4]
        rv.view_perspective = "PERSP"
        rv.view_rotation = Quaternion((0.78, 0.48, 0.21, 0.34)).normalized()
        rv.view_location, rv.view_distance = (0.3, 0.2, 0.1), 9.0
        rv.view_camera_offset, rv.view_camera_zoom = (0, 0), 0
        P.use_rotate_around_active = P.use_mouse_depth_navigate = P.use_zoom_to_mouse = False
        P.view_rotate_method = "TURNTABLE"
        setup()
        rv.update()
        bpy.context.view_layer.update()
        bpy.ops.ed.undo_push(message="start")


def edit(kind="VERT"):
    def go():
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type=kind)
        bpy.ops.mesh.select_all(action="DESELECT")
    return go


def set_(**kw):
    return lambda: [setattr(P, k, v) for k, v in kw.items()]


def drag_real(button, to, **held):
    way = path(to)
    real("MOUSEMOVE", "NOTHING", way[0], **held); yield
    real(button, "PRESS", way[0], **held); yield
    for p in way[1:]:
        real("MOUSEMOVE", "NOTHING", p, **held); yield
    real(button, "RELEASE", way[-1], **held); yield


def nav_mine(kind, to):
    way, region, ui = path(to), view.viewport()[2], bpy.context.preferences.system.ui_scale
    view.do_nav_start({"kind": kind, "x": way[0][0], "y": way[0][1]})
    for a, b in zip(way, way[1:]):
        view.do_nav({"x": b[0], "y": b[1], "px": (b[0] - a[0]) * region.width / ui, "py": (b[1] - a[1]) * region.height / ui})
    view.do_nav_end({})


def key_real(name, at=START, **held):
    real("MOUSEMOVE", "NOTHING", snap(*at), **held); yield
    text = {"unicode": live_input.NUMBERS[name]} if name in live_input.NUMBERS else {}
    real(name, "PRESS", snap(*at), **held, **text); yield
    real(name, "RELEASE", snap(*at), **held); yield


def key_mine(name, at=START, **held):
    x, y = snap(*at)
    view.do_key({"key": name, "x": x, "y": y, **held})


def click_real(at=START, **held):
    real("MOUSEMOVE", "NOTHING", snap(*at), **held); yield
    real("LEFTMOUSE", "PRESS", snap(*at), **held); yield
    real("LEFTMOUSE", "RELEASE", snap(*at), **held); yield


def click_mine(at=START, **held):
    x, y = snap(*at)
    view.do_click({"x": x, "y": y, **held})


def grs_real(keys, to, end=True):
    """keys: G/R/S, then what is pressed while it follows the mouse."""
    way = path(to)
    yield from key_real(keys[0])
    for k in keys[1:]:
        yield from key_real(k.strip("+"), way[0], **({"shift": True} if k.startswith("+") else {}))
    for p in way[1:]:
        real("MOUSEMOVE", "NOTHING", p); yield
    if end:
        real("LEFTMOUSE", "PRESS", way[-1]); yield
        real("LEFTMOUSE", "RELEASE", way[-1]); yield
    else:
        yield from key_real("ESC", to)


def grs_mine(keys, to, end=True):
    way = path(to)
    key_mine(keys[0])
    for k in keys[1:]:
        key_mine(k.strip("+"), **({"shift": True} if k.startswith("+") else {}))
    for x, y in way[1:]:
        view.do_hover({"x": x, "y": y})
    view.do_confirm({}) if end else view.do_cancel({})


none = lambda: None  # noqa: E731
FAR, NEAR = (0.7, 0.62), (0.52, 0.33)
CASES = []


def case(name, setup, a, b, read, eps=2e-3):
    CASES.append((name, setup, a, b, read, 3e-2 if "under the mouse" in name else eps))  # the depth there is read from another drawing


for label, setup in (("orbit", none), ("orbit around the selection", set_(use_rotate_around_active=True)),
                     ("orbit around what is under the mouse", set_(use_mouse_depth_navigate=True)), ("orbit, trackball", set_(view_rotate_method="TRACKBALL")),
                     ("orbit, everything as Blender ships it", set_(use_mouse_depth_navigate=False, use_zoom_to_mouse=True))):
    case(label, setup, lambda: drag_real("MIDDLEMOUSE", FAR), lambda: nav_mine("orbit", FAR), look, 1e-2)
upside = lambda: setattr(view.viewport()[4], "view_rotation", Quaternion((1, 0, 0), 4.0))  # noqa: E731
case("orbit upside down", upside, lambda: drag_real("MIDDLEMOUSE", FAR), lambda: nav_mine("orbit", FAR), look, 1e-2)
camera = lambda: bpy.ops.view3d.view_camera()  # noqa: E731
case("orbit out of the camera", camera, lambda: drag_real("MIDDLEMOUSE", FAR), lambda: nav_mine("orbit", FAR), look, 2e-2)
case("pan", none, lambda: drag_real("MIDDLEMOUSE", FAR, shift=True), lambda: nav_mine("pan", FAR), look, 1e-2)
case("pan at what is under the mouse", set_(use_mouse_depth_navigate=True), lambda: drag_real("MIDDLEMOUSE", FAR, shift=True), lambda: nav_mine("pan", FAR), look, 1e-2)
case("pan in the camera", camera, lambda: drag_real("MIDDLEMOUSE", FAR, shift=True), lambda: nav_mine("pan", FAR), look, 1e-2)
for to in (FAR, NEAR):
    case(f"zoom by dragging {to}", none, lambda to=to: drag_real("MIDDLEMOUSE", to, ctrl=True), lambda to=to: nav_mine("zoom", to), look, 1e-2)
case("zoom to the mouse", set_(use_zoom_to_mouse=True), lambda: drag_real("MIDDLEMOUSE", NEAR, ctrl=True), lambda: nav_mine("zoom", NEAR), look, 1e-2)
case("zoom in the camera", camera, lambda: drag_real("MIDDLEMOUSE", NEAR, ctrl=True), lambda: nav_mine("zoom", NEAR), look, 1e-2)
case("zoom in the camera, to the mouse", lambda: (camera(), set_(use_zoom_to_mouse=True)()), lambda: drag_real("MIDDLEMOUSE", NEAR, ctrl=True), lambda: nav_mine("zoom", NEAR), look, 1e-2)
for wheel, up in (("WHEELUPMOUSE", True), ("WHEELDOWNMOUSE", False)):
    for held in ({}, {"shift": True}, {"ctrl": True}):
        def turn(wheel=wheel, held=held):
            real("MOUSEMOVE", "NOTHING", snap(*START), **held); yield
            real(wheel, "PRESS", snap(*START), **held); yield
        case(f"{wheel} {held}", set_(use_zoom_to_mouse=True), turn,
             lambda up=up, held=held: view.do_wheel({"up": up, "x": snap(*START)[0], "y": snap(*START)[1], **held}), look, 1e-2)

NOTHING = (0.03, 0.9)
MIDDLE = (0.5, 0.5)  # Blender finds no loop of faces at some other places, ours does
case("click", none, click_real, click_mine, things)
case("click on nothing", none, lambda: click_real(NOTHING), lambda: click_mine(NOTHING), things)
case("shift click takes it off", none, lambda: click_real(shift=True), lambda: click_mine(shift=True), things)
for kind in ("VERT", "EDGE", "FACE"):
    case(f"click {kind}", edit(kind), click_real, click_mine, mesh)
    case(f"alt click {kind}: loop", edit(kind), lambda: click_real(MIDDLE, alt=True), lambda: click_mine(MIDDLE, alt=True), mesh)
    case(f"ctrl alt click {kind}: ring", edit(kind), lambda: click_real(MIDDLE, alt=True, ctrl=True), lambda: click_mine(MIDDLE, alt=True, ctrl=True), mesh)


def box_mine(to, **held):
    view.do_box({"points": [snap(*START), snap(*to)], **held})


# With Shift / Ctrl there is nothing to compare: a simulated drag loses the keys held at the press.
case("box", edit(), lambda: drag_real("LEFTMOUSE", (0.6, 0.55)), lambda: box_mine((0.6, 0.55)), mesh)

for keys in ("G", "GX", "GZ", "GZZ", "G+Z", "R", "RX", "RZ", "RYY", "S", "SX", "S+Z", "SYY"):
    seq = []
    for c in keys:
        seq.append("+" + c if seq and seq[-1] == "+" else c)
    seq = [k for i, k in enumerate(seq) if k != "+"]
    case(f"{keys}", none, lambda s=seq: grs_real(s, FAR), lambda s=seq: grs_mine(s, FAR), things, 2e-2)
case("G in edit mode", lambda: (edit()(), bpy.ops.mesh.select_all(action="SELECT")), lambda: grs_real(["G"], FAR), lambda: grs_mine(["G"], FAR), mesh, 2e-2)
case("R X 9 0", none, lambda: grs_real(["R", "X", "NINE", "ZERO"], FAR), lambda: grs_mine(["R", "X", "NINE", "ZERO"], FAR), things)
case("G, cancelled", none, lambda: grs_real(["G"], FAR, False), lambda: grs_mine(["G"], FAR, False), things)
case("G in edit mode, cancelled", lambda: (edit()(), bpy.ops.mesh.select_all(action="SELECT")), lambda: grs_real(["G"], FAR, False), lambda: grs_mine(["G"], FAR, False), mesh)

for name, held in (("NUMPAD_1", {}), ("NUMPAD_3", {"ctrl": True}), ("NUMPAD_4", {}), ("NUMPAD_5", {}), ("NUMPAD_PERIOD", {}), ("HOME", {}), ("NUMPAD_PLUS", {}), ("NUMPAD_0", {})):
    case(f"{name} {held}", none, lambda n=name, h=held: key_real(n, **h), lambda n=name, h=held: key_mine(n, **h), look, 1e-2)
case("A", none, lambda: key_real("A"), lambda: key_mine("A"), things)
case("alt A", none, lambda: key_real("A", alt=True), lambda: key_mine("A", alt=True), things)
case("TAB", none, lambda: key_real("TAB"), lambda: key_mine("TAB"), mesh)
case("TWO in edit mode", edit(), lambda: key_real("TWO"), lambda: key_mine("TWO"), lambda: [float(v) for v in bpy.context.scene.tool_settings.mesh_select_mode])
case("H", none, lambda: key_real("H"), lambda: key_mine("H"), lambda: [float(o.hide_get()) for o in bpy.data.objects])


def duplicate_real():
    real("MOUSEMOVE", "NOTHING", snap(*START)); yield
    real("D", "PRESS", snap(*START), shift=True); yield
    real("D", "RELEASE", snap(*START)); yield
    for p in path(FAR)[1:]:
        real("MOUSEMOVE", "NOTHING", p); yield
    real("LEFTMOUSE", "PRESS", snap(*FAR)); yield
    real("LEFTMOUSE", "RELEASE", snap(*FAR)); yield


def duplicate_mine():
    key_mine("D", shift=True)
    for x, y in path(FAR)[1:]:
        view.do_hover({"x": x, "y": y})
    view.do_confirm({})


case("shift D", none, duplicate_real, duplicate_mine, things, 2e-2)


def play():
    P_view = bpy.context.preferences.view
    P_view.smooth_view = 0
    only = os.environ.get("ONLY")
    for _ in range(10):
        yield
    yield from click_real()  # closes the splash screen, which takes every event till then
    part, parts = map(int, os.environ.get("PART", "0/1").split("/"))  # 0/4 ... 3/4: four at once
    for name, setup, by_blender, by_us, read, eps in CASES[part::parts]:
        if only and only not in name:
            continue
        reset(setup); yield; yield
        start = read()
        for _ in by_blender():
            yield
        yield; yield
        theirs = read()
        reset(setup); yield; yield
        notes.clear()
        error = ""
        try:
            by_us()
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        yield; yield
        ours = read()
        off = max((abs(a - b) for a, b in zip(theirs, ours)), default=0) if len(theirs) == len(ours) else math.inf
        moved = max((abs(a - b) for a, b in zip(theirs, start)), default=0) if len(theirs) == len(start) else math.inf
        ok = off <= eps and not error
        print(f"{'ok  ' if ok else 'FAIL'} {name}: off {off:.4f}, Blender itself changed {moved:.3f} {error} {notes if notes else ''}", flush=True)
        if not ok:
            bad.append(name)
    print("ALL OK" if not bad else f"FAILED: {bad}")
    sys.stdout.flush()
    os._exit(bool(bad))


steps = play()


def step():
    try:
        next(steps)
    except Exception:  # noqa: BLE001
        traceback.print_exc(); sys.stderr.flush(); os._exit(2)
    return 0.01


bpy.app.timers.register(step, first_interval=1)
