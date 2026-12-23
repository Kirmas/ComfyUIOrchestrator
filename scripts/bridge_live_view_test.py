"""Live view of a real Blender window, end to end: add-on <-> server <-> a "page".

Run inside a Blender WITH a window (Xvfb is enough) against a dev server:

    BLENDER_USER_SCRIPTS=... BLENDER_USER_CONFIG=... DISPLAY=:77 \
      /opt/blender/blender --factory-startup --python scripts/bridge_live_view_test.py

(folder set-up as in bridge_blender_test.py). Checks: pairing, frames arrive and
change when the view turns, every mode switch, picking and lasso really select
in Blender, the context names what was picked, a still, keep-as-vertex-group,
undo, and that closing the page stops the drawing.
"""
import json, os, sys, threading, time, traceback, urllib.request
import addon_utils, bpy

BASE, TOKEN = os.environ.get("BASE", "http://127.0.0.1:8011"), "dev-local-token"
OUT = os.environ.get("OUT")


def api(method, path, body=None):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = r.read()
        return json.loads(d) if d else None


addon_utils.enable("orchestrator_bridge", default_set=True)
import orchestrator_bridge as ob  # noqa: E402
from orchestrator_bridge.wsclient import WSClient  # noqa: E402


class Page(WSClient):
    """The browser's half: text and binary, in arrival order."""

    def next(self):
        b0, b1 = self._read(2)
        n = b1 & 0x7F
        n = int.from_bytes(self._read(2 if n == 126 else 8), "big") if n > 125 else n
        data = self._read(n)
        if b0 & 0x0F == 8:
            raise EOFError(data[2:].decode())
        return data if b0 & 0x0F == 2 else json.loads(data)


def test():
    prefs = bpy.context.preferences.addons["orchestrator_bridge"].preferences
    name = f"live-test-{os.getpid()}"
    prefs.server_url, prefs.client_name = BASE, name
    ob.S.main.put(lambda: (ob.forget(), ob.connect()))

    def wait(cond, what, t=20):
        end = time.time() + t
        while time.time() < end:
            if (r := cond()):
                return r
            time.sleep(0.05)
        raise AssertionError(f"timeout: {what}")

    ask = wait(lambda: next((r for r in api("GET", "/api/bridge/pairing") if r["name"] == name), None), "pairing")
    device = api("POST", f"/api/bridge/pairing/{ask['id']}/approve")
    client = wait(lambda: next((c for c in api("GET", "/api/bridge/clients") if c["name"] == name), None), "connected")
    assert "live" in client["features"], client
    page = Page(BASE.replace("http", "ws", 1) + f"/api/bridge/view/{client['id']}/ws?token={TOKEN}")
    inbox, stopped = [], []

    def reader():
        try:
            while True:
                inbox.append(page.next())
        except Exception as exc:  # noqa: BLE001
            stopped.append(exc)
    threading.Thread(target=reader, daemon=True).start()

    def do(op, **kw):
        page.send_text(json.dumps({"op": op, **kw}))

    def until(match, what, start=0, t=20):
        return wait(lambda: next((m for m in inbox[start:] if match(m)), None), what, t)

    live = lambda m: isinstance(m, bytes) and m[0] == 0  # noqa: E731
    st = lambda **kw: (lambda m: isinstance(m, dict) and m.get("op") == "state" and all(m.get(k) == v for k, v in kw.items()))  # noqa: E731

    do("start", size=800)
    first = until(live, "first frame")
    assert first[1:3] == b"\xff\xd8", "a JPEG"
    n = len(inbox); do("frame"); do("orbit", dx=0.2, dy=0.05)
    until(lambda m: live(m) and m != first, "a different picture after the orbit", n)
    t, n = time.time(), len(inbox)
    for _ in range(12):
        k = len(inbox); do("frame"); do("orbit", dx=0.01, dy=0); until(live, "stream", k)
    print("fps (software GL)", round(12 / (time.time() - t), 1))
    for mode in ("EDIT", "SCULPT", "WEIGHT_PAINT", "VERTEX_PAINT", "TEXTURE_PAINT", "OBJECT"):
        n = len(inbox); do("mode", value=mode); until(st(mode=mode), mode, n)
    do("focus"); do("select_mode", value="FACE")
    until(st(mode="EDIT", select_mode=["FACE"]), "face mode")
    do("select", value="none"); n = len(inbox); do("pick", x=0.5, y=0.5); do("context")
    ctx = until(lambda m: isinstance(m, dict) and m.get("op") == "context", "context", n)["context"]
    assert ctx["selection"]["faces"] == 1 and ctx["active_object"] == "Cube" and ctx["selection"]["world_bounds"], ctx
    do("move", zoom=0.3)
    do("select", value="none"); do("xray", value=True); do("select_mode", value="VERT"); n = len(inbox)
    do("lasso", points=[[0, 0], [1, 0], [1, 1], [0, 1]]); do("context")
    ctx = until(lambda m: isinstance(m, dict) and m.get("op") == "context", "context", n)["context"]
    assert ctx["selection"]["vertices"] == 8, ctx
    n = len(inbox); do("keep"); until(lambda m: isinstance(m, dict) and m.get("op") == "note", "keep", n)
    n = len(inbox); do("still")
    still = until(lambda m: isinstance(m, bytes) and m[0] == 1, "still", n)
    if OUT:
        open(OUT, "wb").write(still[1:])
    # Mouse and keys, as the page sends them (what they do exactly: blender_live_input_test.py).
    assert "input" in client["features"]
    note = lambda op: (lambda m: isinstance(m, dict) and m.get("op") == op)  # noqa: E731
    n = len(inbox); do("key", key="TAB", x=0.5, y=0.5); until(st(mode="OBJECT"), "Tab leaves edit mode", n)
    do("key", key="A", x=0.5, y=0.5); n = len(inbox); do("key", key="G", x=0.5, y=0.5)
    until(lambda m: note("state")(m) and m["transform"] and m["transform"]["kind"] == "G", "G starts a move", n)
    do("key", key="X", x=0.5, y=0.5); n = len(inbox); do("hover", x=0.6, y=0.4)
    until(lambda m: note("state")(m) and m["transform"] and m["transform"]["axis"] == "X" and m["transform"]["value"] != "0", "it follows the mouse", n)
    n = len(inbox); do("confirm"); until(st(transform=None), "a click ends it", n)
    for kind in ("orbit", "pan", "zoom"):
        n = len(inbox); do("frame"); do("nav_start", kind=kind, x=0.5, y=0.5); do("nav", x=0.6, y=0.55, px=80, py=30); do("nav_end")
        until(live, kind, n)
    do("wheel", up=True, x=0.5, y=0.5); do("snap", axis="RIGHT"); do("center", x=0.5, y=0.5); do("cursor", x=0.5, y=0.5)
    do("click", x=0.5, y=0.5, shift=False, ctrl=False, alt=False); do("box", points=[[0, 0], [1, 1]], shift=False, ctrl=False)
    n = len(inbox); do("key", key="A", shift=True, x=0.5, y=0.5); until(note("unsupported"), "a menu is said to be one", n)
    assert not [m for m in inbox if note("error")(m)], [m for m in inbox if note("error")(m)]
    n = len(inbox); do("undo"); do("undo"); do("select", value="bogus")
    until(lambda m: isinstance(m, dict) and m.get("op") == "error", "a bad command is an answer", n)
    page.close()
    wait(lambda: not ob.live_view.active(), "stopped with the page")
    api("DELETE", f"/api/bridge/devices/{device['id']}")
    print("OK")


def run():
    code = 1
    try:
        test(); code = 0
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    sys.stdout.flush(); sys.stderr.flush(); os._exit(code)


threading.Thread(target=run, daemon=True).start()
