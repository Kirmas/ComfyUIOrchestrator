"""Test hierarchical /api/bridge/device/targets tree and Blender bridge UI tree + persistence.

Run with backend venv Python:
    backend/.venv/bin/python scripts/bridge_targets_tree_test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
BLENDER = "/opt/blender/blender"


def test_backend_targets_tree():
    print("--- Backend /api/bridge/device/targets tree test ---")
    tmp = tempfile.mkdtemp(prefix="orch_tree_be_")
    child = f"""
import asyncio, json, sys
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient

sys.path.insert(0, {str(BACKEND)!r})

from app.core.bridge import hash_key, new_device_key
from app.db.base import Base, async_session_maker, engine
from app.db.models import BridgeDevice
from app.main import app

async def init():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
asyncio.run(init())

H = {{"Authorization": "Bearer test-token"}}
dev_key = new_device_key()

async def add_dev():
    async with async_session_maker() as db:
        d = BridgeDevice(app="blender", name="tree-test", key_hash=hash_key(dev_key),
                         expires_at=datetime.now(timezone.utc) + timedelta(days=1))
        db.add(d)
        await db.commit()
        await db.refresh(d)
        return str(d.id)
dev_id = asyncio.run(add_dev())

with TestClient(app) as client:
    p = client.post("/api/projects", json={{"name": "Tree Project"}}, headers=H).json()
    pid = p["id"]

    # Main -> Character -> Head -> Hair
    #      -> Character -> Armor
    #      -> Props
    t_main = client.post("/api/tracks", json={{"project_id": pid}}, headers=H).json()
    n_char = client.post("/api/nodes", json={{"track_id": t_main["id"], "step_index": 1, "kind": "asset", "node_type": "asset.single"}}, headers=H).json()
    d_char = client.post("/api/dashboards", json={{"node_id": n_char["id"], "name": "Character"}}, headers=H).json()

    n_props = client.post("/api/nodes", json={{"track_id": t_main["id"], "step_index": 3, "kind": "asset", "node_type": "asset.single"}}, headers=H).json()
    d_props = client.post("/api/dashboards", json={{"node_id": n_props["id"], "name": "Props"}}, headers=H).json()

    t_char = client.post("/api/tracks", json={{"project_id": pid, "dashboard_id": d_char["id"]}}, headers=H).json()
    n_head = client.post("/api/nodes", json={{"track_id": t_char["id"], "step_index": 1, "kind": "asset", "node_type": "asset.single"}}, headers=H).json()
    d_head = client.post("/api/dashboards", json={{"node_id": n_head["id"], "name": "Head"}}, headers=H).json()

    n_armor = client.post("/api/nodes", json={{"track_id": t_char["id"], "step_index": 3, "kind": "asset", "node_type": "asset.single"}}, headers=H).json()
    d_armor = client.post("/api/dashboards", json={{"node_id": n_armor["id"], "name": "Armor"}}, headers=H).json()

    t_head = client.post("/api/tracks", json={{"project_id": pid, "dashboard_id": d_head["id"]}}, headers=H).json()
    n_hair = client.post("/api/nodes", json={{"track_id": t_head["id"], "step_index": 1, "kind": "asset", "node_type": "asset.single"}}, headers=H).json()
    d_hair = client.post("/api/dashboards", json={{"node_id": n_hair["id"], "name": "Hair"}}, headers=H).json()

    targets = client.get("/api/bridge/device/targets", headers={{"Authorization": f"Bearer {{dev_key}}"}}).json()
    proj = next(t for t in targets if t["id"] == pid)
    got = [(g["name"], g["depth"], g["path"], g["has_children"], g["parent_id"]) for g in proj["graphs"]]
    expected = [
        ("Main", 0, "Main", True, None),
        ("Character", 1, "Character", True, None),
        ("Armor", 2, "Character / Armor", False, d_char["id"]),
        ("Head", 2, "Character / Head", True, d_char["id"]),
        ("Hair", 3, "Character / Head / Hair", False, d_head["id"]),
        ("Props", 1, "Props", False, None),
    ]
    assert got == expected, (got, expected)
    print("TARGETS_JSON=" + json.dumps(targets))

    client.delete(f"/api/bridge/devices/{{dev_id}}", headers=H)
    client.delete(f"/api/projects/{{pid}}", headers=H)
"""
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp}/test.db",
        "MEDIA_DIR": f"{tmp}/media",
        "CACHE_DIR": f"{tmp}/cache",
        "API_TOKEN": "test-token",
    }
    try:
        proc = subprocess.run([sys.executable, "-c", child], env=env, cwd=tmp, capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        line = next(l for l in proc.stdout.splitlines() if l.startswith("TARGETS_JSON="))
        targets = json.loads(line.split("=", 1)[1])
        print("Backend targets tree OK!")
        return targets
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_blender_tree_and_persistence(targets):
    print("--- Blender add-on UI tree & persistence test ---")
    tmp = tempfile.mkdtemp(prefix="orch_tree_bl_")
    scripts_dir = Path(tmp) / "scripts" / "addons"
    cfg_dir = Path(tmp) / "config"
    scripts_dir.mkdir(parents=True)
    cfg_dir.mkdir(parents=True)
    os.symlink(BACKEND / "app" / "bridge_plugins" / "blender" / "orchestrator_bridge", scripts_dir / "orchestrator_bridge")

    pid = targets[0]["id"]
    hair_id = next(g["id"] for g in targets[0]["graphs"] if g["name"] == "Hair")
    char_id = next(g["id"] for g in targets[0]["graphs"] if g["name"] == "Character")
    head_id = next(g["id"] for g in targets[0]["graphs"] if g["name"] == "Head")

    targets_full = [
        {"id": "p_other", "name": "Other Project", "graphs": [{"id": None, "name": "Main", "parent_id": None, "depth": 0, "path": "Main", "has_children": False}]},
        targets[0],
    ]

    blender_script = f"""
import sys, json, os, tempfile
sys.path.insert(0, {str(scripts_dir)!r})
import bpy, addon_utils
addon_utils.enable("orchestrator_bridge", default_set=True)
import orchestrator_bridge as ob

targets = {json.dumps(targets_full)!r}
targets = json.loads(targets)
wm = bpy.context.window_manager
ob.S.server = "http://127.0.0.1:8011"
ob.S.state_file = os.path.join({str(cfg_dir)!r}, "state.json")
ob.S.targets = targets
ob._apply_saved_target(wm)

# Initially Main is expanded, so only Main + Character + Props are visible (not Armor/Head/Hair)
names = [it.name for it in wm.orch_graph_items]
assert names == ["Main"], names  # Wait: Other Project has only Main; switch to Tree Project
wm.orch_project = {pid!r}
names = [it.name for it in wm.orch_graph_items]
assert names == ["Main", "Character", "Props"], names

# Expand Character -> Armor and Head appear (Hair still collapsed)
bpy.ops.orchestrator.toggle_graph_node(graph_id={char_id!r})
names = [it.name for it in wm.orch_graph_items]
assert names == ["Main", "Character", "Armor", "Head", "Props"], names

# Expand Head -> Hair appears
bpy.ops.orchestrator.toggle_graph_node(graph_id={head_id!r})
names = [it.name for it in wm.orch_graph_items]
assert names == ["Main", "Character", "Armor", "Head", "Hair", "Props"], names

# Filter by "hair" -> flat path row appears
wm.orch_graph_filter = "hair"
assert len(wm.orch_graph_items) == 1
assert wm.orch_graph_items[0].path == "Character / Head / Hair", wm.orch_graph_items[0].path
bpy.ops.orchestrator.clear_graph_filter()
assert wm.orch_graph_filter == ""

# Select Hair via orch_graph_index -> saved in state.json
hair_idx = next(i for i, it in enumerate(wm.orch_graph_items) if it.graph_id == {hair_id!r})
wm.orch_graph_index = hair_idx
wm.orch_place = False
assert wm.orch_graph == {hair_id!r}
saved = json.load(open(ob.S.state_file))
assert saved["http://127.0.0.1:8011"]["project"] == {pid!r}
assert saved["http://127.0.0.1:8011"]["graph"] == {hair_id!r}
assert saved["http://127.0.0.1:8011"]["place"] is False

# Simulate File -> New / Open (Blender resets wm props to defaults without user callback)
ob.S.expanded = {{"MAIN"}}
ob.S._syncing = True
wm.orch_project = "p_other"
wm.orch_place = True
ob.S._syncing = False
ob._on_load_post(None)
assert wm.orch_project == {pid!r}, wm.orch_project
assert wm.orch_graph == {hair_id!r}, wm.orch_graph
assert wm.orch_place is False
assert [it.name for it in wm.orch_graph_items] == ["Main", "Character", "Armor", "Head", "Hair", "Props"]

# Simulate fresh Blender restart (new _State values loaded from state.json)
ob.S.sel_project = ""
ob.S.sel_graph = "MAIN"
ob.S.sel_place = True
ob.S.graphs_by_project = {{}}
ob.S.expanded = {{"MAIN"}}
ob._load_selection()
ob._apply_saved_target(wm)
assert wm.orch_project == {pid!r}
assert wm.orch_graph == {hair_id!r}
assert wm.orch_place is False
print("BLENDER TREE & PERSISTENCE OK")
"""
    env = {**os.environ, "BLENDER_USER_SCRIPTS": str(scripts_dir), "BLENDER_USER_CONFIG": str(cfg_dir)}
    try:
        proc = subprocess.run(
            [BLENDER, "-b", "--factory-startup", "--python-exit-code", "1", "--python-expr", blender_script],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0 and "BLENDER TREE & PERSISTENCE OK" in proc.stdout, (proc.stdout, proc.stderr)
        print("Blender tree & persistence OK!")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    t = test_backend_targets_tree()
    test_blender_tree_and_persistence(t)
    print("ALL TARGETS TREE TESTS OK")
