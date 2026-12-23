"""ComfyUI Orchestrator bridge for Blender.

Two-way:
- the orchestrator's "Send to Blender" lands an asset in the scene that is
  open right now (at the 3D cursor; sending the same asset again replaces it
  in place);
- "Send to Orchestrator" (sidebar > Orchestrator, or the object's right-click
  menu) exports the selected objects to GLB -- or, from the Image Editor, the
  open image to PNG -- into a project's library, and optionally as a cell on a
  new row of a chosen graph.

The add-on dials out to the server over a WebSocket, so nothing needs to be
opened on this PC. It never holds the site's API token: "Connect" asks the
server to pair, the person approves the request on the site's Settings page
(the same code shows in both places), and this add-on gets its own device key,
valid for a month, kept in Blender's config dir (not in the .blend, not in the
preferences). Server-side counterpart: backend/app/api/routes/bridge.py.
"""

bl_info = {
    "name": "ComfyUI Orchestrator Bridge",
    "author": "ComfyUI Orchestrator",
    "version": (1, 4, 0),
    "blender": (4, 2, 0),
    "location": "3D View > Sidebar > Orchestrator; Image Editor > Image menu",
    "description": "Send assets between ComfyUI Orchestrator and Blender",
    "category": "Import-Export",
}

import importlib
import json
import os
import platform
import queue
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, IntProperty, StringProperty

from . import live_view
from .wsclient import WSClient, WSClosed

try:  # the zip from the orchestrator carries a copy of its blender_addons/groom_precheck.py
    from . import groom_precheck
except ImportError:
    groom_precheck = None

VERSION = "1.5.0"
PROP = "orch_asset_id"


# ---------------------------------------------------------------- state ----
class _State:
    def __init__(self):
        self.thread = None
        self.stop = threading.Event()
        self.ws = None
        self.status = "disconnected"
        self.main = queue.Queue()  # callables to run on Blender's main thread
        self.targets = []  # [{"id","name","graphs":[{"id","name","parent_id","depth","path","has_children"}]}]
        self.last = ""
        self.server = ""
        self.token = ""  # this device's key (never the site's API token)
        self.key_file = ""
        self.key_expires = ""
        self.pair_code = ""
        self.state_file = ""
        self.sel_project = ""
        self.sel_graph = "MAIN"
        self.sel_place = True
        self.graphs_by_project = {}
        self.expanded = {"MAIN"}
        self._syncing = False


S = _State()


def _prefs():
    return bpy.context.preferences.addons[__package__].preferences


def _redraw():
    wm = bpy.context.window_manager
    for win in getattr(wm, "windows", []):
        for area in win.screen.areas:
            area.tag_redraw()


def _set_status(text):
    S.status = text
    S.main.put(_redraw)


def _say(text, error=False):
    """Status line in the panel, plus a popup when there's a window to show it in."""
    def show():
        S.last = text
        _redraw()
        wm = bpy.context.window_manager
        # A timer runs with no window in its context, and popup_menu then
        # crashes Blender outright -- give it one explicitly (none headless).
        if not bpy.app.background and len(wm.windows):
            def draw(menu, _ctx):
                menu.layout.label(text=text)
            with bpy.context.temp_override(window=wm.windows[0]):
                wm.popup_menu(draw, title="Orchestrator", icon="ERROR" if error else "INFO")
        print(f"[orchestrator] {text}")
    S.main.put(show)


# ------------------------------------------------------------------ http ----
def _request(method, path, body=None, headers=None, timeout=120):
    req = urllib.request.Request(S.server.rstrip("/") + path, data=body, method=method)
    if S.token:
        req.add_header("Authorization", f"Bearer {S.token}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        try:
            detail = json.loads(detail).get("detail", detail)
        except ValueError:
            pass
        raise RuntimeError(f"{exc.code}: {detail}") from None


def _multipart(fields, file_field, filename, data, mime):
    boundary = uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
               f"Content-Type: {mime}\r\n\r\n".encode())
    out.append(data)
    out.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


# ----------------------------------------------------------- device key ----
def _keys():
    try:
        with open(S.key_file, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _server_id():
    return S.server.rstrip("/").lower()


def _load_key():
    entry = _keys().get(_server_id()) or {}
    S.token, S.key_expires = entry.get("key", ""), entry.get("expires_at", "")


def _save_key(key, expires_at):
    keys = _keys()
    if key:
        keys[_server_id()] = {"key": key, "expires_at": expires_at}
    else:
        keys.pop(_server_id(), None)
    os.makedirs(os.path.dirname(S.key_file), exist_ok=True)
    fd = os.open(S.key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(keys, f)
    S.token, S.key_expires = key, expires_at


def _state_path():
    if not S.state_file:
        base = os.path.dirname(S.key_file) if S.key_file else bpy.utils.user_resource("CONFIG", path="orchestrator_bridge")
        if base:
            S.state_file = os.path.join(base, "state.json")
    return S.state_file


def _load_selection():
    path = _state_path()
    if not path or not S.server:
        return
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    entry = data.get(_server_id())
    if not isinstance(entry, dict):
        return
    S.sel_project = entry.get("project") or ""
    S.sel_graph = entry.get("graph") or "MAIN"
    if isinstance(entry.get("place"), bool):
        S.sel_place = entry["place"]
    gbp = entry.get("graphs_by_project")
    S.graphs_by_project = dict(gbp) if isinstance(gbp, dict) else {}


def _save_selection():
    path = _state_path()
    if not path or not S.server:
        return
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[_server_id()] = {
        "project": S.sel_project,
        "graph": S.sel_graph,
        "place": S.sel_place,
        "graphs_by_project": S.graphs_by_project,
    }
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass


# ------------------------------------------------------------ connection ----
def _ws_url():
    base = S.server.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[8:] + "/api/bridge/device/ws"
    return "ws://" + base.split("://", 1)[-1] + "/api/bridge/device/ws"


def _pair(name, stop, status):
    """Ask the server to pair and wait for the person to approve it on the
    site. True once a key is stored."""
    status("asking the orchestrator to pair...")
    ask = json.loads(_request("POST", "/api/bridge/device/pair",
                              json.dumps({"app": "blender", "name": name}).encode(),
                              {"Content-Type": "application/json"}, timeout=30))
    S.pair_code = ask["code"]
    status(f"code {ask['code']} -- approve it on the site: Settings > My PC")
    poll = json.dumps({"secret": ask["secret"]}).encode()
    while not stop.wait(2):
        res = json.loads(_request("POST", f"/api/bridge/device/pair/{ask['request_id']}/poll", poll,
                                  {"Content-Type": "application/json"}, timeout=30))
        if res["status"] == "approved":
            S.pair_code = ""
            _save_key(res["key"], res.get("expires_at") or "")
            return True
        if res["status"] == "denied":
            status("pairing was denied on the site")
            return False
        if res["status"] == "expired":
            status("pairing request expired -- press Connect again")
            return False
    return False


def _loop(name, stop):
    """One connection thread. `stop` is its own event: a reconnect starts a new
    thread with a new event, and this one must then touch nothing shared."""
    def status(text):
        if stop is S.stop:
            _set_status(text)

    def finish():
        if stop is S.stop:
            S.thread = None
            S.main.put(_redraw)

    if not S.token:
        try:
            if not _pair(name, stop, status):
                return finish()
        except Exception as exc:  # noqa: BLE001
            status(f"pairing failed: {exc}")
            return finish()

    while not stop.is_set():
        ws = None
        try:
            status("connecting...")
            ws = WSClient(_ws_url(), {"Authorization": f"Bearer {S.token}"})
            ws.send_text(json.dumps({"type": "hello", "version": f"{VERSION} / Blender {bpy.app.version_string}",
                                     "features": [] if bpy.app.background else ["view", "live", "input"]}))
            welcome = json.loads(ws.recv_text())
            if welcome.get("type") != "welcome":
                raise WSClosed(f"unexpected reply {welcome}")
            if stop.is_set():
                break
            S.ws = ws
            status("connected")
            S.main.put(lambda: refresh_targets(quiet=True))
            while True:
                msg = json.loads(ws.recv_text())
                if msg.get("type") == "import":
                    threading.Thread(target=_download, args=(msg,), daemon=True).start()
                elif msg.get("type") == "view":
                    S.main.put(lambda m=msg: live_view.handle(m, _send_view, _send_view_bytes))
        except WSClosed as exc:
            if stop.is_set():
                break
            if exc.code == 4401:
                # expired or revoked: retrying can't help, the person has to approve again
                _save_key("", "")
                status(f"{exc.reason or 'device key no longer valid'} (press Connect)")
                return finish()
            status(f"offline: {exc}")
        except Exception as exc:  # noqa: BLE001 -- any other failure means "retry later"
            if stop.is_set():
                break
            status(f"offline: {exc}")
        finally:
            if ws is not None:
                if S.ws is ws:
                    S.ws = None
                ws.close()
        stop.wait(5)


def _send_view(data):
    ws = S.ws
    if ws is not None:
        try:
            ws.send_text(json.dumps({"type": "view", **data}))
        except OSError:
            pass


def _send_view_bytes(data):
    ws = S.ws
    if ws is not None:
        ws.send_binary(data)


def connect():
    disconnect()
    p = _prefs()
    S.server = p.server_url.strip()
    S.key_file = os.path.join(bpy.utils.user_resource("CONFIG", path="orchestrator_bridge"), "devices.json")
    S.state_file = os.path.join(bpy.utils.user_resource("CONFIG", path="orchestrator_bridge"), "state.json")
    if not S.server:
        _set_status("set the server URL in the add-on preferences")
        return
    _load_key()
    _load_selection()
    S.stop = threading.Event()
    S.thread = threading.Thread(target=_loop, args=(p.client_name.strip() or platform.node(), S.stop), daemon=True)
    S.thread.start()


def disconnect():
    if S.thread is not None:
        S.stop.set()
        ws, S.ws = S.ws, None
        if ws is not None:
            ws.close()
        S.thread = None
    S.status = "disconnected"


def forget():
    """Drop this PC's key for the current server (the site keeps listing the
    device until it expires or is revoked there)."""
    disconnect()
    if not S.key_file:
        S.key_file = os.path.join(bpy.utils.user_resource("CONFIG", path="orchestrator_bridge"), "devices.json")
    S.server = _prefs().server_url.strip()
    _save_key("", "")


def _reply(request_id, ok, message):
    ws = S.ws
    if ws is None:
        return
    try:
        ws.send_text(json.dumps({"type": "result", "request_id": request_id, "ok": ok, "message": message}))
    except OSError:
        pass


# --------------------------------------------------------------- import ----
def _download(msg):
    asset = msg["asset"]
    try:
        data = _request("GET", asset["url"], timeout=600)
        fd, tmp = tempfile.mkstemp(suffix="." + (asset.get("format") or "bin"))
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except Exception as exc:  # noqa: BLE001
        _reply(msg["request_id"], False, f"download failed: {exc}")
        _say(f"Download of {asset.get('filename')} failed: {exc}", error=True)
        return
    S.main.put(lambda: _import(msg, tmp))


def _store_dir(project):
    """Imported files stay on disk (an Alembic cache streams from its file):
    next to the .blend if it's saved, else in Blender's user data dir."""
    safe = "".join(c if c.isalnum() or c in " -_." else "_" for c in (project or "misc")).strip() or "misc"
    if bpy.data.filepath:
        base = os.path.join(os.path.dirname(bpy.data.filepath), "orchestrator")
    else:
        base = bpy.utils.user_resource("DATAFILES", path="orchestrator_bridge", create=True)
    path = os.path.join(base, safe)
    os.makedirs(path, exist_ok=True)
    return path


def _view3d_override():
    wm = bpy.context.window_manager
    for win in getattr(wm, "windows", []):
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                region = next((r for r in area.regions if r.type == "WINDOW"), None)
                return {"window": win, "area": area, "region": region}
    return {}


def _run_importer(fmt, kind, path):
    if fmt in ("glb", "gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    elif fmt == "fbx":
        bpy.ops.import_scene.fbx(filepath=path)
    elif fmt == "abc":
        bpy.ops.wm.alembic_import(filepath=path)
    elif fmt == "groom":
        gl_groom = _groomlab_module()
        if gl_groom is None:
            raise RuntimeError("Enable the GroomLab add-on in Blender to import .groom files")
        names = gl_groom.groom_file_names(path)
        for i in range(len(names)):
            gl_groom.load_groom(bpy.context, path, scalp=None, index=i)
    elif fmt == "obj":
        bpy.ops.wm.obj_import(filepath=path)
    elif fmt == "stl":
        bpy.ops.wm.stl_import(filepath=path)
    elif kind == "image":
        if hasattr(bpy.ops.image, "import_as_mesh_planes"):
            bpy.ops.image.import_as_mesh_planes(files=[{"name": os.path.basename(path)}],
                                                directory=os.path.dirname(path))
        else:
            bpy.data.images.load(path)
    else:
        raise RuntimeError(f"Blender can't import a {kind} ({fmt or 'unknown format'}) asset")


# An Unreal groom from the Groom Exporter is stored the way Unreal reads it (Z up, Y negated,
# centimetres), but Blender's Alembic importer assumes Y-up -- imported naively it lies on its
# side, mirrored and 100x too big. Same fix as the orchestrator's viewer
# (core/blender_abc_to_glb.py, _UE_GROOM_TO_BLENDER): imported (bx, by, bz) -> (bx, -bz, -by).
UE_GROOM_SIGNATURES = (b"Groom Exporter", b"groom_version_major", b"Orchestrator UE Groom")


def _is_ue_groom(path):
    with open(path, "rb") as f:
        data = f.read()
    return any(sig in data for sig in UE_GROOM_SIGNATURES)


def _ue_groom_back_to_blender(objs):
    from mathutils import Matrix
    to_blender = Matrix(((1, 0, 0, 0), (0, 0, -1, 0), (0, -1, 0, 0), (0, 0, 0, 1)))
    unit = Matrix.Scale(0.01 / (bpy.context.scene.unit_settings.scale_length or 1.0), 4)
    for o in objs:
        if o.parent not in objs:
            o.matrix_world = unit @ to_blender @ o.matrix_world


def _import(msg, tmp):
    asset = msg["asset"]
    aid, fmt, kind = asset["id"], (asset.get("format") or "").lower(), asset.get("kind")
    try:
        final = os.path.join(_store_dir(asset.get("project_name")), asset.get("filename") or os.path.basename(tmp))
        shutil.move(tmp, final)

        old = [o for o in bpy.data.objects if o.get(PROP) == aid]
        old_roots = [o for o in old if o.parent not in old]
        # matrix_world is stale until the depsgraph re-evaluates (a location
        # typed a moment ago would read as the old one).
        bpy.context.view_layer.update()
        old_matrix = old_roots[0].matrix_world.copy() if len(old_roots) == 1 else None
        anchor = old_roots[0].matrix_world.translation.copy() if old_roots else bpy.context.scene.cursor.location.copy()
        if bpy.context.object is not None and bpy.context.object.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        gl_groom = _groomlab_module() if old else None
        if gl_groom is not None:
            for o in old:
                gl = getattr(o, "groomlab", None)
                if gl is not None and getattr(gl, "role", "NONE") == "SCALP":
                    try:
                        gl_groom.close(o)
                    except Exception:  # noqa: BLE001
                        pass
        for o in old:
            bpy.data.objects.remove(o, do_unlink=True)
        if gl_groom is not None:
            try:
                gl_groom.forget_cache()
            except Exception:  # noqa: BLE001
                pass

        before = set(bpy.data.objects)
        with bpy.context.temp_override(**_view3d_override()):
            _run_importer(fmt, kind, final)
        new = [o for o in bpy.data.objects if o not in before]
        if fmt == "abc" and _is_ue_groom(final):
            _ue_groom_back_to_blender(new)
        for o in new:
            o[PROP] = aid
        roots = [o for o in new if o.parent not in new]
        if old_matrix is not None and len(roots) == 1:
            roots[0].matrix_world = old_matrix  # replaced in place: keep where it was put
        else:
            for root in roots:
                root.location = root.location + anchor
        what = f"{len(new)} object(s)" if new else "image"
        verb = "replaced" if old else "imported"
        _reply(msg["request_id"], True, f"{verb} {asset.get('filename')} into '{bpy.context.scene.name}' ({what})")
        _say(f"{verb.capitalize()} {asset.get('filename')} from Orchestrator")
    except Exception as exc:  # noqa: BLE001
        _reply(msg["request_id"], False, str(exc))
        _say(f"Import of {asset.get('filename')} failed: {exc}", error=True)


# --------------------------------------------------------------- export ----
def _graph_key(g):
    return g["id"] or "MAIN"


def _project_graphs(project_id):
    proj = next((t for t in S.targets if t["id"] == project_id), None)
    if proj and proj.get("graphs"):
        return proj["graphs"]
    return [{"id": None, "name": "Main", "parent_id": None, "depth": 0, "path": "Main", "has_children": False}]


def _expand_ancestors(graphs, target_gid):
    S.expanded.add("MAIN")
    by_id = {_graph_key(g): g for g in graphs}
    cur = by_id.get(target_gid)
    seen = set()
    while cur is not None:
        key = _graph_key(cur)
        if key in seen:
            break
        seen.add(key)
        pid = cur.get("parent_id") or ("MAIN" if cur.get("depth", 0) > 0 else None)
        if not pid:
            break
        S.expanded.add(pid)
        cur = by_id.get(pid)


def _rebuild_graph_list(wm):
    if wm is None:
        return
    was_syncing = S._syncing
    S._syncing = True
    try:
        graphs = _project_graphs(getattr(wm, "orch_project", ""))
        if not S.expanded:
            S.expanded.add("MAIN")
        flt = (getattr(wm, "orch_graph_filter", "") or "").strip().lower()
        wm.orch_graph_items.clear()
        if flt:
            rows = [
                g for g in graphs
                if flt in (g.get("name") or "").lower() or flt in (g.get("path") or "").lower()
            ]
            for g in rows:
                item = wm.orch_graph_items.add()
                item.graph_id = _graph_key(g)
                item.name = g.get("name") or "Main"
                item.path = g.get("path") or item.name
                item.depth = 0
                item.has_children = False
                item.expanded = False
        else:
            visible_keys = set()
            for g in graphs:
                key = _graph_key(g)
                depth = int(g.get("depth", 0))
                if depth <= 0:
                    visible = True
                else:
                    parent_key = g.get("parent_id") or "MAIN"
                    visible = parent_key in visible_keys and parent_key in S.expanded
                if not visible:
                    continue
                visible_keys.add(key)
                item = wm.orch_graph_items.add()
                item.graph_id = key
                item.name = g.get("name") or "Main"
                item.path = g.get("path") or item.name
                item.depth = depth
                item.has_children = bool(g.get("has_children"))
                item.expanded = key in S.expanded
        cur_gid = getattr(wm, "orch_graph", "MAIN")
        match = next((i for i, it in enumerate(wm.orch_graph_items) if it.graph_id == cur_gid), 0)
        wm.orch_graph_index = match
    finally:
        S._syncing = was_syncing


def _apply_saved_target(wm):
    if wm is None:
        return
    was_syncing = S._syncing
    S._syncing = True
    try:
        wm.orch_place = S.sel_place
        if S.targets:
            proj_ids = [t["id"] for t in S.targets]
            target_pid = S.sel_project if S.sel_project in proj_ids else proj_ids[0]
            wm.orch_project = target_pid
            S.sel_project = target_pid
        else:
            target_pid = getattr(wm, "orch_project", "")
        graphs = _project_graphs(target_pid)
        graph_keys = [_graph_key(g) for g in graphs]
        want_gid = S.graphs_by_project.get(target_pid) or S.sel_graph or "MAIN"
        target_gid = want_gid if want_gid in graph_keys else "MAIN"
        _expand_ancestors(graphs, target_gid)
        wm.orch_graph = target_gid
        S.sel_graph = target_gid
    finally:
        S._syncing = was_syncing
    _rebuild_graph_list(wm)


def _on_project_update(wm, _ctx):
    if S._syncing:
        return
    pid = wm.orch_project
    if not pid:
        return
    was_syncing = S._syncing
    S._syncing = True
    try:
        S.sel_project = pid
        graphs = _project_graphs(pid)
        graph_keys = [_graph_key(g) for g in graphs]
        want_gid = S.graphs_by_project.get(pid, "MAIN")
        target_gid = want_gid if want_gid in graph_keys else "MAIN"
        _expand_ancestors(graphs, target_gid)
        wm.orch_graph = target_gid
        S.sel_graph = target_gid
    finally:
        S._syncing = was_syncing
    _rebuild_graph_list(wm)
    _save_selection()


def _on_graph_update(wm, _ctx):
    if S._syncing:
        return
    pid = getattr(wm, "orch_project", "")
    gid = getattr(wm, "orch_graph", "MAIN")
    S.sel_graph = gid
    if pid:
        S.graphs_by_project[pid] = gid
    _expand_ancestors(_project_graphs(pid), gid)
    _rebuild_graph_list(wm)
    _save_selection()


def _on_graph_index_update(wm, _ctx):
    if S._syncing:
        return
    idx = wm.orch_graph_index
    if 0 <= idx < len(wm.orch_graph_items):
        gid = wm.orch_graph_items[idx].graph_id
        if getattr(wm, "orch_graph", "MAIN") != gid:
            wm.orch_graph = gid


def _on_place_update(wm, _ctx):
    if S._syncing:
        return
    S.sel_place = bool(wm.orch_place)
    _save_selection()


def _on_filter_update(wm, _ctx):
    if S._syncing:
        return
    _rebuild_graph_list(wm)


def refresh_targets(quiet=False):
    if not S.server:
        return

    def work():
        try:
            targets = json.loads(_request("GET", "/api/bridge/device/targets", timeout=30))
        except Exception as exc:  # noqa: BLE001
            if not quiet:
                _say(f"Couldn't load projects: {exc}", error=True)
            return

        def apply():
            S.targets = targets
            _apply_saved_target(getattr(bpy.context, "window_manager", None))
            _redraw()
        S.main.put(apply)
    threading.Thread(target=work, daemon=True).start()


_ENUM_CACHE = {}  # Blender requires enum item strings to stay referenced


def _project_items(_self, _ctx):
    items = [(t["id"], t["name"], "") for t in S.targets] or [("", "(no projects -- refresh)", "")]
    _ENUM_CACHE["p"] = items
    return items


def _graph_items(self, _ctx):
    graphs = _project_graphs(getattr(self, "orch_project", ""))
    items = [(_graph_key(g), g.get("path") or g.get("name") or "Main", "") for g in graphs]
    _ENUM_CACHE["g"] = items
    return items


# glTF has no "emission strength driven by a mask": the exporter writes the strength as a flat
# factor and drops whatever drove it, so a glowing dagger arrived as a solid white-hot blob
# (2026-11-22). Walking the shader graph by hand to find "the one image behind the strength" broke
# the moment the glow got a second input (a flicker/noise mix on top of the mask) -- the walk found
# two linked sockets where it expected one, and bailed out silently, with no warning. Baking the
# live Emission output through Cycles sidesteps that entirely: it does not need to understand the
# graph (mask, flicker, add, mix, anything), it just renders what the material actually produces,
# and that bake is what gets wired into Emission Color for the export.
GLOW_STRENGTH_CAP = 3.0  # a viewer clips; a huge factor turns the orange glow white
GLOW_BAKE_SIZE = 1024


def _bake_glow_for_export(objs, warnings):
    """Bakes each material's live Emission (colour x strength, however the shader arrives at it)
    into a flat image for the glTF export; returns the function that undoes it. Anything it could
    not do is appended to `warnings` (shown to the person)."""
    import numpy as np
    undo = []
    done = set()
    scene = bpy.context.scene
    engine_before = scene.render.engine
    samples_before = getattr(scene.cycles, "samples", None)
    sel_before = list(bpy.context.selected_objects)
    active_before = bpy.context.view_layer.objects.active

    for ob in objs:
        if ob.type != "MESH":
            continue  # hair curves, empties...: nothing to bake
        for slot in getattr(ob, "material_slots", []):
            mat = slot.material
            if mat is None or not mat.use_nodes or mat.name in done:
                continue
            done.add(mat.name)
            nt = mat.node_tree
            for bsdf in [n for n in nt.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled"]:
                strength, color = bsdf.inputs["Emission Strength"], bsdf.inputs["Emission Color"]
                if not strength.is_linked and not color.is_linked:
                    continue  # flat emission already exports fine as-is
                if not ob.data.uv_layers:
                    warnings.append(f"{mat.name}: '{ob.name}' has no UVs -- can't bake its glow for export")
                    continue

                img = bpy.data.images.new("orch_glow_" + mat.name, GLOW_BAKE_SIZE, GLOW_BAKE_SIZE,
                                          alpha=False, float_buffer=True)
                # Set BEFORE any read/write of .pixels, never again after: Blender silently
                # zeroes an image's buffer (alpha aside) the moment colorspace_settings.name
                # changes on an image that already has data -- verified directly (2026-11-22).
                # Missing this is why the first cut of this bake shipped a blank black texture:
                # the JSON looked right (an emissiveTexture slot was there), nothing glowed.
                # "sRGB" (not "Non-Color") because glTF emissive textures are sRGB-encoded by
                # spec -- Blender applies that encode on save only when the tag says so.
                img.colorspace_settings.name = "sRGB"
                node = nt.nodes.new("ShaderNodeTexImage")
                node.image = img
                for n in nt.nodes:
                    n.select = False
                node.select = True
                active_node_before = nt.nodes.active
                nt.nodes.active = node

                bpy.ops.object.select_all(action="DESELECT")
                ob.select_set(True)
                bpy.context.view_layer.objects.active = ob
                scene.render.engine = "CYCLES"
                scene.cycles.samples = 32
                try:
                    bpy.ops.object.bake(type="EMIT")
                except RuntimeError as exc:
                    warnings.append(f"{mat.name}: emission bake failed ({exc}) -- "
                                    f"the glow will export as a flat colour")
                    nt.nodes.remove(node)
                    bpy.data.images.remove(img)
                    nt.nodes.active = active_node_before
                    continue

                px = np.empty(GLOW_BAKE_SIZE * GLOW_BAKE_SIZE * 4, dtype=np.float32)
                img.pixels.foreach_get(px)
                px = px.reshape(-1, 4)
                # the 99.5th percentile, not the true max: at this sample count a noise-driven
                # glow (like the flicker on the quill) leaves a handful of firefly pixels that
                # would otherwise make emissiveStrength swing wildly between two sends of the
                # same, unchanged material.
                peak = float(np.percentile(px[:, :3], 99.5)) if px[:, :3].max() > 0 else 0.0
                out_strength = min(max(peak, 1.0), GLOW_STRENGTH_CAP)
                if peak > 0:
                    px[:, :3] = np.minimum(px[:, :3] / peak, 1.0)  # keep the baked shape, clip the firefly tail
                px[:, 3] = 1.0
                img.pixels.foreach_set(px.ravel())
                img.pack()

                old_color_value = tuple(color.default_value)
                old_color_links = [(l.from_socket, l.to_socket) for l in color.links]
                for l in list(color.links):
                    nt.links.remove(l)
                link = nt.links.new(node.outputs["Color"], color)

                old_strength_value = strength.default_value
                old_strength_links = [(l.from_socket, l.to_socket) for l in strength.links]
                for l in list(strength.links):
                    nt.links.remove(l)
                strength.default_value = out_strength

                def restore(nt=nt, node=node, img=img, link=link,
                            color=color, old_color_value=old_color_value, old_color_links=old_color_links,
                            strength=strength, old_strength_value=old_strength_value,
                            old_strength_links=old_strength_links, active_node=active_node_before):
                    nt.links.remove(link)
                    nt.nodes.remove(node)
                    bpy.data.images.remove(img)
                    color.default_value = old_color_value
                    for a, b in old_color_links:
                        nt.links.new(a, b)
                    strength.default_value = old_strength_value
                    for a, b in old_strength_links:
                        nt.links.new(a, b)
                    nt.nodes.active = active_node
                undo.append(restore)

    scene.render.engine = engine_before
    if samples_before is not None:
        scene.cycles.samples = samples_before
    bpy.ops.object.select_all(action="DESELECT")
    for o in sel_before:
        o.select_set(True)
    bpy.context.view_layer.objects.active = active_before

    def undo_all():
        for fn in reversed(undo):
            fn()
    return undo_all


# Same problem as the glow, for the rest of the surface (2026-11-22, the bracers): glTF only
# understands an image wired (almost) straight into Principled BSDF. A material that *computes*
# Base Color / Metallic / Roughness (masks x parameters through Mix/Multiply) or its normal (vector
# maths into a Normal Map) is not followed by the exporter -- it grabs the first image it meets
# upstream, so the bracers arrived in the raw blue/pink of their mask texture. The fix is the same
# as the glow's: bake what the material actually produces, wire the bakes in for the export only,
# then put the graph back exactly as it was.
SURFACE_BAKE_MIN, SURFACE_BAKE_MAX = 512, 2048


def _src(socket):
    return socket.links[0].from_node if socket.is_linked else None


def _is_image(node):
    return node is not None and node.bl_idname == "ShaderNodeTexImage" and node.image is not None


def _exports_as_is(bsdf):
    """Which inputs the glTF exporter already maps faithfully (unlinked, or an image straight in;
    metallic/roughness may also come through a Separate Color of an image; the normal through a
    Normal Map whose Color is an image)."""
    def scalar_ok(sock):
        n = _src(sock)
        if n is None or _is_image(n):
            return True
        return n.bl_idname in ("ShaderNodeSeparateColor", "ShaderNodeSeparateRGB") and _is_image(_src(n.inputs[0]))
    base = bsdf.inputs["Base Color"]
    normal = _src(bsdf.inputs["Normal"])
    return {
        "base": not base.is_linked or _is_image(_src(base)),
        "mr": scalar_ok(bsdf.inputs["Metallic"]) and scalar_ok(bsdf.inputs["Roughness"]),
        "normal": normal is None or (normal.bl_idname == "ShaderNodeNormalMap" and _is_image(_src(normal.inputs["Color"]))),
    }


def _bake_size(nt):
    sizes = [max(n.image.size) for n in nt.nodes if _is_image(n)]
    return int(min(max(max(sizes, default=1024), SURFACE_BAKE_MIN), SURFACE_BAKE_MAX))


def _bake_into(ob, nt, img, bake_type, **kw):
    """Bake `bake_type` of `ob` into `img` through a temporary active image node in `nt`.

    Cycles bakes every material of the object at once and refuses unless each one has an active
    image node, so the object's *other* materials get a throwaway target for the duration."""
    targets = [(nt, img)]
    scratch = None
    for slot in ob.material_slots:
        m = slot.material
        if m is not None and m.use_nodes and m.node_tree is not nt and all(t is not m.node_tree for t, _ in targets):
            if scratch is None:
                scratch = bpy.data.images.new("orch_bake_scratch", 64, 64, float_buffer=True)
            targets.append((m.node_tree, scratch))
    added = []
    for tree, image in targets:
        node = tree.nodes.new("ShaderNodeTexImage")
        node.image = image
        for n in tree.nodes:
            n.select = False
        node.select = True
        added.append((tree, node, tree.nodes.active))
        tree.nodes.active = node
    bpy.ops.object.select_all(action="DESELECT")
    ob.select_set(True)
    bpy.context.view_layer.objects.active = ob
    try:
        bpy.ops.object.bake(type=bake_type, **kw)
    finally:
        for tree, node, active in added:
            tree.nodes.remove(node)
            tree.nodes.active = active
        if scratch is not None:
            bpy.data.images.remove(scratch)


def _bake_socket(ob, nt, out_node, socket, img):
    """Bake whatever `socket` receives (colour or value) by routing it through an Emission shader."""
    emit = nt.nodes.new("ShaderNodeEmission")
    surface = out_node.inputs["Surface"]
    old = [l.from_socket for l in surface.links]
    for l in list(surface.links):
        nt.links.remove(l)
    nt.links.new(socket.links[0].from_socket, emit.inputs["Color"])
    nt.links.new(emit.outputs["Emission"], surface)
    try:
        _bake_into(ob, nt, img, "EMIT")
    finally:
        nt.nodes.remove(emit)
        for s in old:
            nt.links.new(s, surface)


def _bake_surface_for_export(objs, warnings):
    """Bakes computed Base Color / Metallic+Roughness / Normal of each material into images and
    wires them in for the glTF export; returns the undo. Problems go to `warnings`."""
    import numpy as np
    undo = []
    done = set()
    scene = bpy.context.scene
    engine_before = scene.render.engine
    samples_before = getattr(scene.cycles, "samples", None)
    sel_before = list(bpy.context.selected_objects)
    active_before = bpy.context.view_layer.objects.active
    scene.render.engine = "CYCLES"
    scene.cycles.samples = 4

    def new_image(name, size, color):
        img = bpy.data.images.new(name, size, size, alpha=False, float_buffer=True)
        # before any pixel access -- see the colorspace note in _bake_glow_for_export
        img.colorspace_settings.name = "sRGB" if color else "Non-Color"
        return img

    def rewire(nt, socket, from_socket):
        old_links = [l.from_socket for l in socket.links]
        old_value = tuple(socket.default_value) if hasattr(socket.default_value, "__len__") else socket.default_value
        for l in list(socket.links):
            nt.links.remove(l)
        nt.links.new(from_socket, socket)

        def restore():
            for l in list(socket.links):
                nt.links.remove(l)
            socket.default_value = old_value
            for s in old_links:
                nt.links.new(s, socket)
        undo.append(restore)

    def add_node(nt, kind, image=None):
        node = nt.nodes.new(kind)
        if image is not None:
            node.image = image
        undo.append(lambda nt=nt, node=node: nt.nodes.remove(node))
        return node

    try:
        for ob in objs:
            if ob.type != "MESH":
                continue
            for slot in getattr(ob, "material_slots", []):
                mat = slot.material
                if mat is None or not mat.use_nodes or mat.name in done:
                    continue
                done.add(mat.name)
                nt = mat.node_tree
                out = nt.get_output_node("CYCLES") or nt.get_output_node("ALL")
                bsdfs = [n for n in nt.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled"]
                if out is None or not bsdfs:
                    continue
                bsdf = bsdfs[0]
                ok = _exports_as_is(bsdf)
                if all(ok.values()):
                    continue
                if not ob.data.uv_layers:
                    warnings.append(f"{mat.name}: '{ob.name}' has no UVs -- its computed colours can't be baked")
                    continue
                size = _bake_size(nt)
                tag = "orch_" + mat.name
                try:
                    # the normal first, while the material's own surface is still connected
                    if not ok["normal"]:
                        img = new_image(tag + "_normal", size, False)
                        _bake_into(ob, nt, img, "NORMAL", normal_space="TANGENT")
                        img.pack()
                        undo.append(lambda img=img: bpy.data.images.remove(img))
                        tex = add_node(nt, "ShaderNodeTexImage", img)
                        nmap = add_node(nt, "ShaderNodeNormalMap")
                        nt.links.new(tex.outputs["Color"], nmap.inputs["Color"])
                        rewire(nt, bsdf.inputs["Normal"], nmap.outputs["Normal"])
                    if not ok["base"]:
                        img = new_image(tag + "_base", size, True)
                        _bake_socket(ob, nt, out, bsdf.inputs["Base Color"], img)
                        img.pack()
                        undo.append(lambda img=img: bpy.data.images.remove(img))
                        tex = add_node(nt, "ShaderNodeTexImage", img)
                        rewire(nt, bsdf.inputs["Base Color"], tex.outputs["Color"])
                    if not ok["mr"]:
                        # glTF packs them into one image: G = roughness, B = metallic
                        n = size * size
                        packed = np.ones((n, 4), dtype=np.float32)
                        for channel, name in ((1, "Roughness"), (2, "Metallic")):
                            sock = bsdf.inputs[name]
                            if sock.is_linked:
                                tmp = new_image(tag + "_tmp", size, False)
                                _bake_socket(ob, nt, out, sock, tmp)
                                px = np.empty(n * 4, dtype=np.float32)
                                tmp.pixels.foreach_get(px)
                                packed[:, channel] = px.reshape(-1, 4)[:, 0]
                                bpy.data.images.remove(tmp)
                            else:
                                packed[:, channel] = sock.default_value
                        img = new_image(tag + "_metal_rough", size, False)
                        img.pixels.foreach_set(packed.ravel())
                        img.pack()
                        undo.append(lambda img=img: bpy.data.images.remove(img))
                        tex = add_node(nt, "ShaderNodeTexImage", img)
                        sep = add_node(nt, "ShaderNodeSeparateColor")
                        nt.links.new(tex.outputs["Color"], sep.inputs[0])
                        rewire(nt, bsdf.inputs["Roughness"], sep.outputs[1])
                        rewire(nt, bsdf.inputs["Metallic"], sep.outputs[2])
                except RuntimeError as exc:
                    warnings.append(f"{mat.name}: bake failed ({exc}) -- it will export as Blender guesses")
    finally:
        scene.render.engine = engine_before
        if samples_before is not None:
            scene.cycles.samples = samples_before
        bpy.ops.object.select_all(action="DESELECT")
        for o in sel_before:
            o.select_set(True)
        bpy.context.view_layer.objects.active = active_before

    def undo_all():
        for fn in reversed(undo):
            fn()
    return undo_all


def _upload(path, filename, mime, wm_project, wm_graph, place, source_path, groom=False):
    fields = {"project_id": wm_project, "dashboard_id": "" if wm_graph in ("", "MAIN") else wm_graph,
              "place": "true" if place else "false", "source_path": source_path,
              "groom": "true" if groom else "false"}

    def work():
        try:
            with open(path, "rb") as f:
                data = f.read()
            body, ctype = _multipart(fields, "file", filename, data, mime)
            res = json.loads(_request("POST", "/api/bridge/device/upload", body, {"Content-Type": ctype}, timeout=600))
            where = " and placed on a new row" if res.get("placed") else ""
            _say(f"Sent {filename} to the project library{where}")
        except Exception as exc:  # noqa: BLE001
            _say(f"Sending {filename} failed: {exc}", error=True)
        finally:
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)
    threading.Thread(target=work, daemon=True).start()


def _check_target(op, wm):
    if S.status != "connected":
        op.report({"ERROR"}, f"Not connected to the orchestrator ({S.status})")
        return False
    if not wm.orch_project:
        op.report({"ERROR"}, "Pick a project first (Refresh if the list is empty)")
        return False
    return True


# Blender runs an operator on its one main thread, so a second click during the multi-second bake is
# not concurrent: the window is frozen, the click waits in the event queue and fires the moment the
# first send returns -- a second, identical send. A flag that is cleared on return can't see it, so
# an identical send (same objects) that starts within this window of the last one finishing is the
# queued click, not a deliberate re-send (that takes a human longer than this).
_SEND_DEBOUNCE_S = 1.5
_last_send = {"key": None, "done": 0.0}


def _rigs_of(objs):
    """Armatures the selected meshes are skinned to (Armature modifier) or
    parented under. The glTF exporter writes a skin only when its armature is
    in the export set, so selecting just the mesh -- the natural thing to do
    with one part of a rig -- used to arrive as a static mesh."""
    rigs = []
    for o in objs:
        cands = [m.object for m in getattr(o, "modifiers", []) if m.type == "ARMATURE" and m.object]
        p = o.parent
        while p is not None:
            if p.type == "ARMATURE":
                cands.append(p)
            p = p.parent
        for r in cands:
            if r not in objs and r not in rigs:
                rigs.append(r)
    return rigs


def _include_rigs(ctx, objs):
    """Temporarily select (and show) the rigs of `objs`; returns an undo."""
    rigs = _rigs_of(objs)
    saved = [(r, r.select_get(), r.hide_get(), r.hide_viewport) for r in rigs]
    for r in rigs:
        r.hide_viewport = False
        r.hide_set(False)
        r.select_set(True)

    def undo():
        for r, sel, hidden, hide_vp in saved:
            r.select_set(sel)
            r.hide_set(hidden)
            r.hide_viewport = hide_vp
    return rigs, undo


def _groomlab_module():
    """Return GroomLab's `groom` module if the extension is installed/enabled, else None."""
    for addon in getattr(bpy.context.preferences, "addons", ()):
        mod = addon.module
        if mod == "groomlab" or mod.endswith(".groomlab"):
            try:
                return importlib.import_module(mod + ".groom")
            except ImportError:
                return None
    return None


def _is_groomlab_curves(obj):
    gl = getattr(obj, "groomlab", None)
    return gl is not None and getattr(gl, "role", "NONE") in ("GUIDES", "HAIR")


def _groomlab_scalp_objs(objs, active=None):
    """Deduplicated GroomLab scalp objects for any selected GUIDES/HAIR objects (never plain SCALP)."""
    scalps = []
    for o in objs:
        if not _is_groomlab_curves(o):
            continue
        scalp = o.groomlab.scalp
        if scalp is not None and scalp not in scalps:
            scalps.append(scalp)
    if active is not None and _is_groomlab_curves(active):
        ascalp = active.groomlab.scalp
        if ascalp in scalps:
            scalps.remove(ascalp)
            scalps.insert(0, ascalp)
    return scalps


def _groomlab_scalps(objs, active=None):
    scalps = _groomlab_scalp_objs(objs, active)
    return (_groomlab_module(), scalps) if scalps else (None, [])


def _groom_exporter_ready():
    """Is the Groom Exporter add-on (groom.buttonexport) installed and enabled here?"""
    try:
        bpy.ops.groom.buttonexport.get_rna_type()
        return True
    except (KeyError, AttributeError):
        return False


class _GroomNotReady(Exception):
    pass


def _groom_pipelines():
    """The person's own Groom Exporter node pipelines: (tree, Export Information node, objects).

    The node keeps what it exports in a CLASS-level dict that only its UI refreshes
    (`update_attributes`), so it is refreshed here per node and read at once -- and again
    right before an export, which reads that same shared dict."""
    out = []
    for tree in bpy.data.node_groups:
        if tree.bl_idname != "GroomExporterNode":
            continue
        for node in tree.nodes:
            if node.bl_idname != "GroomExportNodeType":
                continue
            try:
                node.update_attributes()
            except Exception:  # noqa: BLE001 -- a half-built pipeline is just not a candidate
                continue
            objs = [d["obj"] for d in node.unique_nodes.values()]
            if objs:
                out.append((tree, node, objs))
    return out


def _pick_pipeline(hair):
    """The pipeline covering most of the selected hair, or None."""
    best, best_n = None, 0
    for tree, node, objs in _groom_pipelines():
        n = sum(1 for o in hair if o in objs)
        if n > best_n:
            best, best_n = (tree, node, objs), n
    return best


def _run_groom_export(ctx, path, select=None, prepare=None):
    """groom.buttonexport (on the selection) with our scale. `select` = the objects to export,
    or `prepare()` selects them (a pipeline's own preparation). The person's selection is put
    back afterwards.

    The exporter reads each object's attribute mapping from the EVALUATED copy, which stays
    stale until the original is tagged -- the same trap the scenes hit (CLAUDE.md, Groom
    Exporter): a mapping set a moment ago then exports without those groom_* attributes. So
    every exported object is tagged and the view layer re-evaluated first."""
    if ctx.object is not None and ctx.object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    vl = ctx.view_layer
    sel_before = list(ctx.selected_objects)
    active_before = vl.objects.active
    if prepare is not None:
        prepare()
    if select:
        for o in ctx.scene.objects:
            o.select_set(o in select)
        vl.objects.active = select[0]
    for o in ctx.selected_objects:
        if o.type == "CURVES":
            o.update_tag()
    vl.update()
    try:
        res = bpy.ops.groom.buttonexport(filepath=path, groom_scale=ctx.scene.unit_settings.scale_length * 100.0,
                                         groom_width_scale=True, groom_radius_to_diameter=True,
                                         groom_animation=False)
    finally:
        for o in ctx.scene.objects:
            o.select_set(o in sel_before)
        vl.objects.active = active_before
    if "FINISHED" not in res or not os.path.exists(path):
        raise RuntimeError(f"the Groom Exporter returned {res}")


def _export_groom_pipeline(ctx, tree, node, path):
    """Export exactly as the person's 'Export the selected curves' button would: their curve
    selectors, their attribute mapping, their groom properties. Only the scale is ours
    (scene units -> centimetres), since that button asks for it in a dialog."""
    node.update_attributes()
    trimmed = {key[0]: data["index"] for key, data in node.error_message_trim.items()}
    if trimmed:
        raise _GroomNotReady("strands with a single point (they crash Unreal's import): " +
                             "; ".join(f"{name}: {len(idx)}" for name, idx in trimmed.items()))
    objs = [d["obj"] for d in node.unique_nodes.values()]
    # The node's own preparation (its mapping onto the objects + selecting them), run here rather
    # than inside the operator (node_execution) so the objects can be re-evaluated in between.
    _run_groom_export(ctx, path, prepare=node.export_preparation)
    return objs


def _export_groom(ctx, hair, path):
    """Fallback when the file has no Groom Exporter node pipeline for this hair: an Unreal
    Groom .abc through the add-on's plain export -- the same steps the orchestrator's own
    scenes take (blender_scene_server.groom_export): fill the add-on's
    attribute mapping from the default names, refuse a groom the pre-check finds broken
    (1-point curves crash Unreal), scale to centimetres. Only the shown hair objects go: a
    hidden one (a *_GuideRef feeding guides in) would leave as an extra, broken group."""
    vl = ctx.view_layer
    shown = [o for o in hair if not o.hide_render and not (o.name in vl.objects and o.hide_get())]
    if not shown:
        raise _GroomNotReady("all the selected hair is hidden")
    if groom_precheck is not None:
        groom_precheck.map_attributes(shown)
        bad = [f"{r['object']}: " + "; ".join(r["issues"]) for r in groom_precheck.report(shown) if r["issues"]]
        if bad:
            raise _GroomNotReady("\n".join(bad))
    _run_groom_export(ctx, path, select=shown)
    return shown


def _target_objects(ctx):
    objs = list(ctx.selected_objects or [])
    if objs:
        return objs
    active = getattr(ctx, "active_object", None)
    return [active] if active is not None and _is_groomlab_curves(active) else []


def _send_label(ctx):
    objs = _target_objects(ctx)
    if not objs:
        return "Send to Orchestrator"
    if _groomlab_scalp_objs(objs, getattr(ctx, "active_object", None)):
        return "Send Groom (.groom)"
    if any(o.type == "CURVES" for o in objs):
        return "Send Groom (.abc)"
    return "Send Mesh (.glb)"


class ORCH_OT_send_selected(bpy.types.Operator):
    bl_idname = "orchestrator.send_selected"
    bl_label = "Send to Orchestrator"
    bl_description = "Export the selected objects as GLB into the chosen project (with the skeleton they are skinned to)"

    @classmethod
    def poll(cls, ctx):
        return bool(_target_objects(ctx))

    def execute(self, ctx):
        wm = ctx.window_manager
        if not _check_target(self, wm):
            return {"CANCELLED"}
        if ctx.object is not None and ctx.object.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        objs = _target_objects(ctx)
        key = tuple(sorted(o.name for o in objs))
        if key == _last_send["key"] and time.monotonic() - _last_send["done"] < _SEND_DEBOUNCE_S:
            return {"CANCELLED"}  # the click that queued up while the previous send was baking
        name = (ctx.active_object or objs[0]).name if len(objs) == 1 else (ctx.active_object or objs[0]).name + "_group"
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
        tmpdir = tempfile.mkdtemp(prefix="orch_")
        # Hair (Blender Curves objects) does not exist in glTF -- the exporter silently drops it --
        # so a selection with hair goes as Alembic: an Unreal Groom through the Groom Exporter
        # add-on when it is installed here (so the asset can go on to Unreal as it is), else
        # Blender's plain Alembic (shown fine in the orchestrator, but no groom for Unreal).
        gl_groom, gl_scalps = _groomlab_scalps(objs, ctx.active_object)
        hair = [o for o in objs if o.type == "CURVES"]
        groom = bool(hair) and _groom_exporter_ready()
        if gl_scalps:
            ext, mime = "groom", "application/x-groomlab"
            groom = False
        elif hair:
            ext, mime = "abc", "model/alembic"
        else:
            ext, mime = "glb", "model/gltf-binary"
        path = os.path.join(tmpdir, f"{safe}.{ext}")
        # use_active_scene: the exporter's default is EVERY scene in the .blend, so a file with several
        # scenes sent the whole project's meshes (97 MB for one dagger) along with the selection.
        # cursor_set: a masked/driven glow gets baked through Cycles before export (see
        # _bake_glow_for_export), which blocks Blender's main thread for a few seconds -- the first
        # bake in a session is slower still (Cycles compiles its kernels). Without this the window
        # looks frozen and a second click fires a second, independent send.
        ctx.window.cursor_set("WAIT")
        if gl_scalps:
            if gl_groom is None:
                ctx.window.cursor_set("DEFAULT")
                self.report({"ERROR"}, "GroomLab add-on is not enabled")
                return {"CANCELLED"}
            try:
                for i, scalp in enumerate(gl_scalps):
                    gl_groom.save_groom(scalp, path, up_axis="Y", merge=i > 0)
            except Exception as exc:  # noqa: BLE001
                shutil.rmtree(tmpdir, ignore_errors=True)
                self.report({"ERROR"}, f"GroomLab save failed, nothing sent:\n{exc}")
                return {"CANCELLED"}
            finally:
                ctx.window.cursor_set("DEFAULT")
            maps_tmp = os.path.join(tmpdir, "groomlab")
            if os.path.isdir(maps_tmp) and any(True for _r, _d, fs in os.walk(maps_tmp) if fs):
                self.report({"WARNING"}, "External painted texture maps aren't bundled inside .groom "
                                         "(vertex/guide maps are included)")
            owned = set()
            for scalp in gl_scalps:
                owned.add(scalp)
                sgl = scalp.groomlab
                for sub in (sgl.hair, sgl.guides):
                    if sub is not None:
                        owned.add(sub)
                for extra in getattr(sgl, "extra_scalps", ()):
                    if getattr(extra, "object", None) is not None:
                        owned.add(extra.object)
            others = [o.name for o in objs if o not in owned]
            self.report({"INFO"}, "GroomLab groom goes as .groom (editable graph + guides + scalp)" +
                        (f"; not in it: {', '.join(others)} -- send those separately" if others else ""))
        elif groom:
            pipeline = _pick_pipeline(hair)
            try:
                if pipeline:
                    tree, node, _ = pipeline
                    sent = _export_groom_pipeline(ctx, tree, node, path)
                    self.report({"INFO"}, f"Using your Groom Exporter pipeline '{tree.name}'")
                else:
                    sent = _export_groom(ctx, hair, path)
            except _GroomNotReady as exc:
                self.report({"ERROR"}, f"Not a valid groom yet, nothing sent:\n{exc}")
                return {"CANCELLED"}
            finally:
                ctx.window.cursor_set("DEFAULT")
            others = [o.name for o in objs if o not in sent]
            extra = [o.name for o in sent if o not in objs]
            self.report({"INFO"}, "Hair goes as an Unreal Groom (.abc)" +
                        (f"; also in it (the pipeline exports them together): {', '.join(extra)}" if extra else "") +
                        (f"; not in it: {', '.join(others)} -- send those separately" if others else ""))
        elif hair:
            try:
                frame = ctx.scene.frame_current
                bpy.ops.wm.alembic_export(filepath=path, selected=True,
                                          start=frame, end=frame, export_hair=True)
            finally:
                ctx.window.cursor_set("DEFAULT")
            self.report({"WARNING"}, "Groom Exporter add-on not enabled: hair goes as plain Alembic "
                                     "(fine to view, not an Unreal groom)")
        else:
            self._export_glb(ctx, objs, path)
        _upload(path, f"{safe}.{ext}", mime, wm.orch_project, wm.orch_graph, wm.orch_place,
                f"{bpy.data.filepath or 'unsaved'}:{name}", groom=groom)
        self.report({"INFO"}, f"Sending {safe}.{ext}...")
        _last_send.update(key=key, done=time.monotonic())
        return {"FINISHED"}

    def _export_glb(self, ctx, objs, path):
        try:
            warnings = []
            undo_glow = _bake_glow_for_export(objs, warnings)
            try:
                undo_surface = _bake_surface_for_export(objs, warnings)
            except Exception:
                undo_glow()
                raise

            def undo():
                undo_surface()
                undo_glow()
            for w in warnings:
                self.report({"WARNING"}, w)
            rigs, unrig = _include_rigs(ctx, objs)
            if rigs:
                self.report({"INFO"}, "With skeleton: " + ", ".join(r.name for r in rigs))
            try:
                bpy.ops.export_scene.gltf(filepath=path, export_format="GLB", use_selection=True, use_visible=True,
                                          use_active_scene=True)
            finally:
                unrig()
                undo()
        finally:
            ctx.window.cursor_set("DEFAULT")


class ORCH_OT_send_image(bpy.types.Operator):
    bl_idname = "orchestrator.send_image"
    bl_label = "Send Image to Orchestrator"
    bl_description = "Save the open image as PNG into the chosen project"

    @classmethod
    def poll(cls, ctx):
        return getattr(ctx.space_data, "image", None) is not None

    def execute(self, ctx):
        wm = ctx.window_manager
        if not _check_target(self, wm):
            return {"CANCELLED"}
        img = ctx.space_data.image
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in os.path.splitext(img.name)[0]) or "image"
        tmpdir = tempfile.mkdtemp(prefix="orch_")
        path = os.path.join(tmpdir, safe + ".png")
        if img.type == "RENDER_RESULT":
            img.save_render(path)
        else:
            copy = img.copy()
            try:
                copy.filepath_raw = path
                copy.file_format = "PNG"
                copy.save()
            finally:
                bpy.data.images.remove(copy)
        _upload(path, safe + ".png", "image/png", wm.orch_project, wm.orch_graph, wm.orch_place,
                f"{bpy.data.filepath or 'unsaved'}:{img.name}")
        self.report({"INFO"}, f"Sending {safe}.png...")
        return {"FINISHED"}


class ORCH_OT_connect(bpy.types.Operator):
    bl_idname = "orchestrator.connect"
    bl_label = "Connect"

    def execute(self, _ctx):
        connect()
        return {"FINISHED"}


class ORCH_OT_disconnect(bpy.types.Operator):
    bl_idname = "orchestrator.disconnect"
    bl_label = "Disconnect"

    def execute(self, _ctx):
        disconnect()
        _redraw()
        return {"FINISHED"}


class ORCH_OT_forget(bpy.types.Operator):
    bl_idname = "orchestrator.forget"
    bl_label = "Forget pairing"
    bl_description = "Delete this PC's device key; Connect will then ask for approval again"

    def execute(self, _ctx):
        forget()
        _redraw()
        return {"FINISHED"}


class ORCH_GraphItem(bpy.types.PropertyGroup):
    graph_id: StringProperty()
    name: StringProperty()
    path: StringProperty()
    depth: IntProperty()
    has_children: BoolProperty()
    expanded: BoolProperty()


class ORCH_UL_graphs(bpy.types.UIList):
    def draw_item(self, context, layout, _data, item, _icon, _active_data, _active_propname, _index):
        row = layout.row(align=True)
        filtering = bool((getattr(context.window_manager, "orch_graph_filter", "") or "").strip())
        if filtering:
            row.label(text=item.path or item.name, icon="HOME" if item.graph_id == "MAIN" else "NODETREE")
            return
        for _ in range(item.depth):
            row.separator(factor=1.2)
        if item.has_children:
            op = row.operator(
                "orchestrator.toggle_graph_node",
                text="",
                icon="DISCLOSURE_TRI_DOWN" if item.expanded else "DISCLOSURE_TRI_RIGHT",
                emboss=False,
            )
            op.graph_id = item.graph_id
        else:
            row.label(text="", icon="BLANK1")
        row.label(text=item.name, icon="HOME" if item.graph_id == "MAIN" else "NODETREE")


class ORCH_OT_toggle_graph_node(bpy.types.Operator):
    bl_idname = "orchestrator.toggle_graph_node"
    bl_label = "Expand / collapse container"
    bl_options = {"INTERNAL"}

    graph_id: StringProperty()

    def execute(self, ctx):
        if self.graph_id in S.expanded:
            S.expanded.discard(self.graph_id)
        else:
            S.expanded.add(self.graph_id)
        _rebuild_graph_list(ctx.window_manager)
        _redraw()
        return {"FINISHED"}


class ORCH_OT_clear_graph_filter(bpy.types.Operator):
    bl_idname = "orchestrator.clear_graph_filter"
    bl_label = "Clear filter"
    bl_options = {"INTERNAL"}

    def execute(self, ctx):
        ctx.window_manager.orch_graph_filter = ""
        return {"FINISHED"}


class ORCH_OT_refresh(bpy.types.Operator):
    bl_idname = "orchestrator.refresh"
    bl_label = "Refresh projects"

    def execute(self, _ctx):
        refresh_targets()
        return {"FINISHED"}


def _draw_target(layout, ctx):
    wm = ctx.window_manager
    row = layout.row(align=True)
    row.prop(wm, "orch_project", text="")
    row.operator("orchestrator.refresh", text="", icon="FILE_REFRESH")

    graphs = _project_graphs(getattr(wm, "orch_project", ""))
    cur_gid = getattr(wm, "orch_graph", "MAIN")
    cur_g = next((g for g in graphs if _graph_key(g) == cur_gid), None)
    cur_path = (cur_g.get("path") or cur_g.get("name")) if cur_g else "Main"
    layout.label(text=f"Target: {cur_path}", icon="NODETREE")

    frow = layout.row(align=True)
    frow.prop(wm, "orch_graph_filter", text="", icon="VIEWZOOM")
    if getattr(wm, "orch_graph_filter", ""):
        frow.operator("orchestrator.clear_graph_filter", text="", icon="X")

    layout.template_list("ORCH_UL_graphs", "", wm, "orch_graph_items", wm, "orch_graph_index", rows=5, maxrows=8)
    layout.prop(wm, "orch_place")


class ORCH_PT_panel(bpy.types.Panel):
    bl_label = "Orchestrator"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Orchestrator"

    def draw(self, ctx):
        col = self.layout.column()
        connected = S.status == "connected"
        if S.pair_code and S.thread is not None and not S.token:
            box = col.box()
            box.label(text="Approve on the site:", icon="KEY_HLT")
            box.label(text="Settings > My PC")
            box.label(text=f"code  {S.pair_code}")
        else:
            col.label(text=S.status, icon="LINKED" if connected else "UNLINKED")
        if S.thread is None:
            col.operator("orchestrator.connect")
        else:
            col.operator("orchestrator.disconnect")
        if S.key_expires:
            col.label(text=f"key valid until {S.key_expires[:10]}")
        col.separator()
        _draw_target(col, ctx)
        col.operator("orchestrator.send_selected", text=_send_label(ctx), icon="EXPORT")
        if live_view.active():
            col.label(text="This viewport is open on the site", icon="HIDE_OFF")
        if S.last:
            col.separator()
            col.label(text=S.last)


class ORCH_PT_image(bpy.types.Panel):
    bl_label = "Orchestrator"
    bl_space_type = "IMAGE_EDITOR"
    bl_region_type = "UI"
    bl_category = "Orchestrator"

    def draw(self, ctx):
        col = self.layout.column()
        col.label(text=S.status, icon="LINKED" if S.status == "connected" else "UNLINKED")
        _draw_target(col, ctx)
        col.operator("orchestrator.send_image", icon="EXPORT")


def _restart(_self, _ctx):
    if S.thread is not None:
        connect()


class ORCH_Preferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    server_url: StringProperty(name="Server URL", default="http://192.168.0.3:8000", update=_restart)
    client_name: StringProperty(name="This PC's name", default=platform.node(), update=_restart)
    auto_connect: BoolProperty(name="Connect when Blender starts", default=True)

    def draw(self, _ctx):
        col = self.layout.column()
        col.prop(self, "server_url")
        col.prop(self, "client_name")
        col.prop(self, "auto_connect")
        row = col.row()
        row.operator("orchestrator.connect", text="Connect / pair")
        row.operator("orchestrator.forget")
        col.label(text="No token needed: Connect asks the site, you approve it there "
                       "(Settings > My PC). The key lasts a month.")


def _object_menu(self, _ctx):
    self.layout.separator()
    self.layout.operator("orchestrator.send_selected", icon="EXPORT")


def _image_menu(self, _ctx):
    self.layout.separator()
    self.layout.operator("orchestrator.send_image", icon="EXPORT")


def _pump():
    while True:
        try:
            fn = S.main.get_nowait()
        except queue.Empty:
            break
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            print(f"[orchestrator] {exc}")
    # A finger on the phone's screen can't wait a quarter of a second.
    return 0.01 if live_view.active() else 0.25


def _autostart():
    """Reconnect by itself only with a key already in hand -- a new pairing
    request is only ever made by pressing Connect, never at every start-up."""
    try:
        p = _prefs()
    except KeyError:
        return None
    if p.auto_connect and p.server_url.strip():
        S.server = p.server_url.strip()
        S.key_file = os.path.join(bpy.utils.user_resource("CONFIG", path="orchestrator_bridge"), "devices.json")
        S.state_file = os.path.join(bpy.utils.user_resource("CONFIG", path="orchestrator_bridge"), "state.json")
        _load_key()
        _load_selection()
        if S.token:
            connect()
        else:
            _set_status("not paired -- press Connect")
    return None


@bpy.app.handlers.persistent
def _on_load_post(_dummy):
    wm = getattr(bpy.context, "window_manager", None)
    if wm is not None:
        _apply_saved_target(wm)


CLASSES = (ORCH_GraphItem, ORCH_UL_graphs, ORCH_OT_toggle_graph_node, ORCH_OT_clear_graph_filter,
           ORCH_OT_send_selected, ORCH_OT_send_image, ORCH_OT_connect, ORCH_OT_disconnect, ORCH_OT_forget,
           ORCH_OT_refresh,
           ORCH_PT_panel, ORCH_PT_image, ORCH_Preferences)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    wm = bpy.types.WindowManager
    wm.orch_project = EnumProperty(name="Project", items=_project_items, update=_on_project_update)
    wm.orch_graph = EnumProperty(name="Graph", items=_graph_items, update=_on_graph_update)
    wm.orch_graph_filter = StringProperty(name="Filter", default="",
                                          description="Filter containers by name or path",
                                          update=_on_filter_update)
    wm.orch_graph_items = CollectionProperty(type=ORCH_GraphItem)
    wm.orch_graph_index = IntProperty(name="Graph index", default=0, update=_on_graph_index_update)
    wm.orch_place = BoolProperty(name="Also place as a cell", default=True,
                                 description="Besides the project library, put it on a new row of the graph",
                                 update=_on_place_update)
    bpy.types.VIEW3D_MT_object_context_menu.append(_object_menu)
    bpy.types.IMAGE_MT_image.append(_image_menu)
    bpy.app.handlers.load_post.append(_on_load_post)
    bpy.app.timers.register(_pump, persistent=True)
    bpy.app.timers.register(_autostart, first_interval=1.0)


def unregister():
    live_view.stop()
    disconnect()
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
    if bpy.app.timers.is_registered(_pump):
        bpy.app.timers.unregister(_pump)
    bpy.types.VIEW3D_MT_object_context_menu.remove(_object_menu)
    bpy.types.IMAGE_MT_image.remove(_image_menu)
    wm = bpy.types.WindowManager
    del wm.orch_project, wm.orch_graph, wm.orch_graph_filter, wm.orch_graph_items, wm.orch_graph_index, wm.orch_place
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
