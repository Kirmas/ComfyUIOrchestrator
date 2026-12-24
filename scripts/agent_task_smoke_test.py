"""End to end: a native.agent_task node, the worker, a (fake) agent over real MCP,
live Blender scenes, and the result landing in the grid.

    backend/.venv/bin/python scripts/agent_task_smoke_test.py [--self-run]

--self-run checks only the in_current_chat path (no Blender, a few seconds).
Starts its own throwaway dev server (port 8013) pointed at scripts/fake_agent_runner.py
(port 8766), so it needs nothing running beforehand -- but stop any other dev server
first: two API processes over one scenes directory fight over it (CLAUDE.md).
Builds its own meshes; removes the project and assets it made.
"""
import asyncio
import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import numpy as np
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.core.mesh_simplify import _vertex_normals, _write_glb  # noqa: E402

API, RUNNER, TOKEN = "http://127.0.0.1:8013", "http://127.0.0.1:8766", "dev-local-token"
procs: list[subprocess.Popen] = []
failures = 0
made_projects: list[str] = []
client: httpx.Client


def check(cond, message):
    global failures
    print(("  ok: " if cond else "FAIL: ") + message)
    failures += 0 if cond else 1


def start_api():
    env = {**os.environ, "AGENT_RUNNER_URL": RUNNER}
    p = subprocess.Popen(
        [str(ROOT / "backend/.venv/bin/uvicorn"), "app.main:app", "--host", "127.0.0.1", "--port", "8013"],
        cwd=ROOT / "backend", env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    procs.append(p)
    for _ in range(120):
        try:
            if client.get("/api/health").status_code == 200:
                return p
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise SystemExit("API server did not start")


def restart_api():
    api_proc = procs.pop()
    api_proc.send_signal(signal.SIGTERM)
    try:
        api_proc.wait(10)
    except subprocess.TimeoutExpired:
        api_proc.kill()
    return start_api()


def start():
    global client
    procs.append(subprocess.Popen([str(ROOT / "backend/.venv/bin/python"), str(ROOT / "scripts/fake_agent_runner.py"), "8766", API, TOKEN]))
    client = httpx.Client(base_url=API, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=120)
    for _ in range(60):
        try:
            if httpx.get(f"{RUNNER}/_log").status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    else:
        raise SystemExit("fake runner did not start")
    start_api()


def stop():
    for p in procs:
        p.send_signal(signal.SIGTERM)
    for p in procs:
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()


def ok(resp, codes=(200, 201, 202, 204)):
    if resp.status_code not in codes:
        raise SystemExit(f"FAIL: {resp.request.method} {resp.request.url.path} -> {resp.status_code} {resp.text[:400]}")
    return resp.json() if resp.content and "json" in resp.headers.get("content-type", "") else resp.content


def sphere_glb() -> bytes:
    theta, phi = np.linspace(0, np.pi, 31), np.linspace(0, 2 * np.pi, 60, endpoint=False)
    pts = np.array([[np.sin(t) * np.cos(p), np.sin(t) * np.sin(p), np.cos(t)] for t in theta for p in phi], dtype=np.float32)
    faces = []
    for r in range(30):
        for s in range(60):
            a, b = r * 60 + s, r * 60 + (s + 1) % 60
            faces += [(a, a + 60, b), (b, a + 60, b + 60)]
    faces = np.array(faces, dtype=np.int32)
    return _write_glb(pts, _vertex_normals(pts, faces), faces, None)


def png() -> bytes:
    buf = io.BytesIO()
    Image.new("L", (64, 64), 255).save(buf, "PNG")
    return buf.getvalue()


def make_task(instruction: str, extra_params: dict | None = None):
    """Build mesh + mask cells and an agent_task node over them, without running it."""
    project = ok(client.post("/api/projects", json={"name": "agent task smoke"}))
    made_projects.append(project["id"])
    track = ok(client.post("/api/tracks", json={"project_id": project["id"]}))
    mesh_cell = ok(client.post("/api/nodes", json={"track_id": track["id"], "step_index": 0, "kind": "asset", "node_type": "asset.single"}))
    mesh = ok(client.post(f"/api/nodes/{mesh_cell['id']}/upload-asset", files={"file": ("m.glb", sphere_glb(), "model/gltf-binary")}))
    mask = ok(client.post("/api/assets/upload", files={"file": ("mask.png", png(), "image/png")}))
    node = ok(client.post("/api/nodes", json={
        "track_id": track["id"], "step_index": 1, "kind": "workflow", "node_type": "native.agent_task",
        "params": {"instruction": instruction, "provider": "claude", **(extra_params or {})},
        "inputs": [{"type": "explicit", "output_id": mesh["id"]}, {"type": "explicit", "output_id": mask["id"]}]}))
    return node, mesh, mask, track


def mcp_call(tool: str, **args) -> dict:
    """One tool call over the real MCP transport, as a chat agent makes it."""
    async def go():
        async with streamablehttp_client(f"{API}/mcp/", headers={"Authorization": f"Bearer {TOKEN}"}) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await session.call_tool(tool, args)

    result = asyncio.run(go())
    text = result.content[0].text if result.content else ""
    return {"tool_error": text} if result.isError else json.loads(text)


def run_task(instruction: str, wait_s: float = 120, extra_params: dict | None = None, cancel_after: float | None = None, restart_after: float | None = None):
    """make_task + run it; return (node, last, ...)."""
    node, mesh, mask, track = make_task(instruction, extra_params)
    ok(client.post(f"/api/nodes/{node['id']}/generate", json={}))
    started = time.time()
    last = node
    while time.time() - started < wait_s:
        last = ok(client.get(f"/api/nodes/{node['id']}"))
        if restart_after is not None and time.time() - started > restart_after:
            restart_api()
            restart_after = None
            continue
        if cancel_after and time.time() - started > cancel_after:
            ok(client.post(f"/api/nodes/{node['id']}/cancel"))
            cancel_after = None
        if last["status"] in ("done", "error", "cancelled", "discarded"):
            break
        time.sleep(0.5)
    return node, last, mesh, mask, track


def runner_log() -> dict:
    return httpx.get(f"{RUNNER}/_log").json()


def library_temporaries() -> int:
    import sqlite3

    db = sqlite3.connect(ROOT / "backend/dev.db")
    return db.execute("select count(*) from assets where node_id is null and meta like '%blender_scene%'").fetchone()[0]


def self_run():
    print("[self-run] run_node(in_current_chat=True): the calling chat does the task itself")
    before, own_chat = len(runner_log()), "0123456789ab"
    node, mesh, mask, track = make_task("Do it in this chat")
    claim = mcp_call("run_node", node_id=node["id"], chat_id=own_chat, in_current_chat=True)
    check(claim.get("task_id") == node["id"] and claim.get("status") == "running", f"node claimed: {claim}")
    restart_api()
    check(ok(client.get(f"/api/nodes/{node['id']}"))["status"] == "running", "the claim survives an API restart")
    done = mcp_call("finish_task", task_id=node["id"], asset_ids=[mesh["id"]], message="self-run result")
    check(done.get("status") == "done", f"finish_task accepted: {done}")
    check(ok(client.get(f"/api/nodes/{node['id']}"))["status"] == "done", "node is done")
    out_nodes = ok(client.get(f"/api/projects/{track['project_id']}/recipe"))["steps"][2]["nodes"]
    outputs = ok(client.get(f"/api/nodes/{out_nodes[0]['node_id']}/outputs"))
    check(len(outputs) == 1 and (outputs[0].get("meta") or {}).get("agent_note") == "self-run result", "result landed as the node's own output")
    check(client.get(f"/api/assets/{mesh['id']}/file").status_code == 200, "the handed-in asset still exists")
    again = mcp_call("finish_task", task_id=node["id"], asset_ids=[mask["id"]], message="revised")
    check(again.get("replaced_existing") is True, f"a second finish_task replaces the result: {again}")
    out_id = out_nodes[0]["node_id"]
    for ids, kind in (([mesh["id"], mask["id"]], "asset.select"), ([mask["id"]], "asset.single")):
        mcp_call("finish_task", task_id=node["id"], asset_ids=ids, message="again")
        cell = ok(client.get(f"/api/nodes/{out_id}"))["node_type"]
        count = len(ok(client.get(f"/api/nodes/{out_id}/outputs")))
        check(cell == kind and count == len(ids), f"{len(ids)} file(s) replace the result as {cell}")
    node, *_ = make_task("Claim then cancel")
    claim = mcp_call("run_node", node_id=node["id"], chat_id=own_chat, in_current_chat=True)
    check(claim.get("status") == "running", f"second node claimed: {claim}")
    ok(client.post(f"/api/nodes/{node['id']}/cancel"))
    for _ in range(20):  # cancelling goes through the job queue
        status = ok(client.get(f"/api/nodes/{node['id']}"))["status"]
        if status != "running":
            break
        time.sleep(0.25)
    check(status == "discarded", f"a claimed node can be cancelled: {status}")
    check(len(runner_log()) == before, "no child chat was ever opened")


def main():
    try:
        start()
        self_run()
        if "--self-run" in sys.argv:
            return
        print("[ok] the agent makes a result")
        temps_before = library_temporaries()
        node, last, mesh, mask, track = run_task("Make the sphere 50% wider [ok]")
        log = runner_log()
        chat = next(iter(log.values()))
        check(last["status"] == "done", f"node finished: {last['status']} {last.get('error') or ''}")
        check(len(log) == 1, "exactly one agent chat was opened")
        check(chat["create"]["kind"] == "project" and chat["create"]["project_id"], "it is a project chat bound to the project")
        check(len(chat["messages"]) == 1 and mesh["id"] in chat["messages"][0] and mask["id"] in chat["messages"][0], "the task message lists both inputs by id")
        check(chat["messages"][0].startswith("Task: Make the sphere 50% wider"), "the first line becomes the chat title")
        check(chat.get("viewed_image") is True, "the agent could LOOK at the image input (view_asset over MCP)")
        check(chat.get("saw_render") is True, "the agent was sent a picture by scene_render")
        check("agent_error" not in chat, f"the agent's tool calls all worked ({chat.get('agent_error')})")
        jobs = ok(client.get(f"/api/nodes/{node['id']}/jobs"))
        check(jobs and jobs[0]["external_job_id"] == chat["id"] and jobs[0]["retries"] == 0, "the job's external id IS the chat id, no retries")
        out_nodes = [n for n in ok(client.get(f"/api/projects/{track['project_id']}/recipe"))["steps"][2]["nodes"]]
        outputs = ok(client.get(f"/api/nodes/{out_nodes[0]['node_id']}/outputs"))
        check(len(outputs) == 1 and outputs[0]["kind"] == "mesh", f"one mesh landed in the grid: {[o['kind'] for o in outputs]}")
        data = client.get(f"/api/assets/{outputs[0]['id']}/file").content
        check(data[:4] == b"glTF", "and it is a real GLB")
        check((outputs[0].get("meta") or {}).get("agent_note") == "made it 50% wider", "the agent's note is kept with the asset")
        check(library_temporaries() == temps_before, "the agent's temporary export was cleaned out of the library")
        check(ok(client.get("/api/scenes"))["live"] == 0, "the agent's scene was destroyed")

        print("[input] handing back an input must not delete it")
        node, last, mesh, mask, track = run_task("Nothing to change [input]")
        check(last["status"] == "done", f"node finished: {last['status']} {last.get('error') or ''}")
        check(client.get(f"/api/assets/{mesh['id']}/file").status_code == 200, "the INPUT asset still exists")

        print("[fail] the agent says it can't, then overrides the error with a late result")
        before = len(runner_log())
        node, last, mesh, mask, track = run_task("Add a tail [fail]")
        jobs = ok(client.get(f"/api/nodes/{node['id']}/jobs"))
        check(last["status"] == "error" and "mesh has no head" in (jobs[0].get("error") or ""), f"node is an error, the job carries the agent's reason: {jobs[0].get('error')}")
        check(len(runner_log()) - before == 1, "failure did NOT trigger an automatic retry (still one chat)")
        check(jobs[0]["status"] == "error" and len(jobs) == 1, "a single job, ended as an error")

        late = ok(client.post(f"/api/agent-tasks/{jobs[0]['external_job_id']}/result", json={"asset_ids": [mesh["id"]], "message": "actually figured it out"}))
        check(late.get("recovered_from_error") is True and late["status"] == "done", f"late finish_task cleared error: {late}")
        after_node = ok(client.get(f"/api/nodes/{node['id']}"))
        after_jobs = ok(client.get(f"/api/nodes/{node['id']}/jobs"))
        check(after_node["status"] == "done" and after_node.get("error") is None, f"node flipped to done with error cleared: {after_node['status']} / {after_node.get('error')}")
        check(after_jobs[0]["status"] == "done" and after_jobs[0].get("error") is None, f"job flipped to done with error cleared: {after_jobs[0]['status']} / {after_jobs[0].get('error')}")
        out_nodes = ok(client.get(f"/api/projects/{track['project_id']}/recipe"))["steps"][2]["nodes"]
        outputs = ok(client.get(f"/api/nodes/{out_nodes[0]['node_id']}/outputs"))
        check(len(outputs) == 1 and (outputs[0].get("meta") or {}).get("agent_note") == "actually figured it out", "late result landed in the grid")

        print("[silent] the agent stops without finishing, then recovers via node_id")
        before = len(runner_log())
        node, last, mesh, mask, track = run_task("Do something [silent]", wait_s=60)
        new_chat = [c for c in runner_log().values() if "[silent]" in c["messages"][0]][-1]
        jobs = ok(client.get(f"/api/nodes/{node['id']}/jobs"))
        check(last["status"] == "error" and "finish_task" in (jobs[0].get("error") or ""), f"node is an error, the job says why: {jobs[0].get('error')}")
        check(len(new_chat["messages"]) == 2 and "finish_task" in new_chat["messages"][1], "it was nudged exactly once")
        check(len(runner_log()) - before == 1, "no automatic retry (still one chat)")
        late_by_node = ok(client.post(f"/api/agent-tasks/{node['id']}/result", json={"asset_ids": [mesh["id"]], "message": "delivered via node_id"}))
        check(late_by_node.get("recovered_from_error") is True and ok(client.get(f"/api/nodes/{node['id']}"))["status"] == "done", "errored node recovered by node_id too")

        print("[restart] API restarts mid-task; agent finishes after restart")
        node, last, mesh, mask, track = run_task("Work across restart [restart]", wait_s=60, restart_after=1.5)
        check(last["status"] == "done", f"node survived API restart and finished: {last['status']} {last.get('error') or ''}")
        out_nodes = ok(client.get(f"/api/projects/{track['project_id']}/recipe"))["steps"][2]["nodes"]
        outputs = ok(client.get(f"/api/nodes/{out_nodes[0]['node_id']}/outputs"))
        check(len(outputs) == 1 and (outputs[0].get("meta") or {}).get("agent_note") == "finished after API restart", "result landed after API restart")

        print("[restart_idle] API restarts while agent is idle; recovery nudge collects result")
        node, last, mesh, mask, track = run_task("Idle across restart [restart_idle]", wait_s=60, restart_after=1.0)
        check(last["status"] == "done", f"idle agent was nudged after restart and finished: {last['status']} {last.get('error') or ''}")
        idle_chat = [c for c in runner_log().values() if "[restart_idle]" in c["messages"][0]][-1]
        check(len(idle_chat["messages"]) >= 2 and "restarted" in idle_chat["messages"][1], "recovery nudge told the agent the server restarted")

        print("[slow] cancelling a running task stops the agent (even after a restart)")
        node, last, *_ = run_task("Take forever [slow]", wait_s=60, restart_after=1.5, cancel_after=6)
        slow_chat = [c for c in runner_log().values() if "[slow]" in c["messages"][0]][-1]
        check(last["status"] in ("cancelled", "error", "discarded") and last["status"] != "done", f"node is no longer running: {last['status']}")
        check(slow_chat["stops"] >= 1, f"the chat was stopped ({slow_chat['stops']}x)")
    finally:
        for pid in made_projects:
            httpx.delete(f"{API}/api/projects/{pid}", headers={"Authorization": f"Bearer {TOKEN}"}, timeout=60)
        stop()


main()
print("ALL CHECKS PASSED" if not failures else f"{failures} FAILED")
sys.exit(1 if failures else 0)
