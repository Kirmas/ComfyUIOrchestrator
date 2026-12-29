"""Offline PC bridge checks. Run with backend/.venv/bin/python scripts/pc_codex_test.py."""
import asyncio
import json
import base64
import io
import zipfile
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "backend/app/bridge_plugins"
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "agent_runner"),
                str(PLUGINS / "pc/OrchestratorPC"), str(PLUGINS / "blender/orchestrator_bridge")]
temp = tempfile.TemporaryDirectory()
base = Path(temp.name)
os.environ.update(HOME=temp.name, RUNNER_DATA_DIR=temp.name, DATABASE_URL="sqlite+aiosqlite:///:memory:",
                  API_TOKEN="local-test", AGY_BIN="/nonexistent")
import companion
import windows_pc
import codex_pc
import codex_desktop
import runner
import pc_link
from common import Config
from app.api.routes import system, bridge, agent_chats
from app.core.bridge import hub
from fastapi import HTTPException


async def controls():
    ws = SimpleNamespace(client=None)
    sent = []

    async def receive(raw):
        msg = json.loads(raw)
        sent.append(msg["action"])
        hub.handle_message(pc, {"type": "result", "request_id": msg["request_id"], "ok": True})

    ws.send_text = receive
    old = hub.register("old", "pc", "old", "1", ws, pc=bridge._pc_info({}))
    assert old.pc["providers"] == ["claude"]
    pc = hub.register("new", "pc", "new", "2", ws, ["pc_control"],
                      bridge._pc_info({"pc": {"providers": ["codex"], "autostart": False}}))

    def visible():
        return system._power_overview(config={"configured": False}, status={"state": "idle"})["pcs"]

    assert visible() == [{"name": "new", "device_id": "new", "id": pc.id}]
    for c, device, headers, status in [(old, "old", {}, 409), (pc, "old", {}, 409),
                                        (pc, "new", {bridge.AGENT_ACTOR_HEADER: "agent"}, 403)]:
        try:
            await bridge.pc_control(c.id, bridge.PcControl(device_id=device, action="shutdown"), SimpleNamespace(headers=headers))
            raise AssertionError("invalid device or actor accepted")
        except HTTPException as exc:
            assert exc.status_code == status
    for action in ("autostart_on", "autostart_off", "shutdown"):
        await bridge.pc_control(pc.id, bridge.PcControl(device_id="new", action=action), SimpleNamespace(headers={}))
        assert pc.pc["autostart"] == (action == "autostart_on")
    assert sent == ["autostart_on", "autostart_off", "shutdown"]
    hub.unregister(pc)
    hub.unregister(old)
    assert not visible()
    old_models = agent_chats.Response('{"providers": [{"id": "codex"}]}')
    origin = agent_chats.Response('{"provider":"codex"}')
    with patch.object(agent_chats, "_call", AsyncMock(return_value=origin)), patch.object(agent_chats, "list_models", AsyncMock(return_value=old_models)):
        try:
            await agent_chats.create_pc_task(SimpleNamespace(from_chat="origin", provider=None))
            raise AssertionError("old runner could silently start Claude")
        except HTTPException as exc:
            assert exc.status_code == 409


def windows():
    reg = MagicMock()
    values = {}

    def query(key, name):
        if name not in values:
            raise FileNotFoundError
        return values[name], reg.REG_SZ

    reg.QueryValueEx.side_effect = query
    reg.SetValueEx.side_effect = lambda k, n, _, typ, v: values.update({n: v})
    reg.DeleteValue.side_effect = lambda k, n: values.pop(n)
    with patch.dict(sys.modules, winreg=reg), patch.dict(os.environ, SystemRoot="windows"), \
            patch.object(companion, "WINDOWS", True), patch.object(windows_pc.subprocess, "run") as run:
        run.return_value.returncode = 0
        client = companion.Companion(Config(base))
        client.turns["active"] = SimpleNamespace(spec={"provider": "codex"})
        try:
            client.control("shutdown")
            raise AssertionError("busy PC accepted shutdown")
        except ValueError:
            pass
        run.assert_not_called()
        client.turns.clear()
        client.control("shutdown")
        assert run.call_args.args[0] == [windows_pc.system_tool("shutdown.exe"), "/s", "/t", "0"]
        windows_pc.set_autostart(True)
        assert windows_pc.autostart() and 'start.cmd' in values[windows_pc.ENTRY]
        windows_pc.set_autostart(False)
        assert not windows_pc.autostart() and not values


async def codex(cfg, pc):
    chat, err, _ = runner.do_create_chat({"kind": "pc", "provider": "codex", "pc": pc, "api_token": "local-test",
                                         "api_url": "http://example.invalid", "permission_mode": "full"})
    assert chat, err
    profile, provider = runner.PROFILES["pc"], runner.provider_of(chat)
    assert profile.mode_for(chat, provider) == "desktop"
    chat.turn_state = {}
    spec = profile.spec(chat)
    with patch.object(asyncio, "to_thread", AsyncMock()) as wake:
        proc = await profile.spawn(chat, provider, spec, "", [])
        assert wake.call_args.args[-1]["provider"] == "codex"
    launch = dict(proc.run.launch, chat_id=chat.id)
    client = codex_pc.Session(cfg, launch, [])
    image = base / "test.png"
    image.write_bytes(b"pic")
    await provider.begin(chat, proc, spec, "hello", [image])
    await proc.begun(chat.turn_state)
    assert json.loads(client.prepare(proc.run.inputs[0]["data"]))["method"] == "initialize"
    await provider.on_event(chat, proc, {"id": "init", "result": {}}, None)
    rpc = json.loads(client.prepare(proc.run.inputs[-1]["data"]))
    params = rpc["params"]
    assert rpc["method"] == "thread/start" and params["cwd"] == pc["folder"]
    assert not {"sandbox", "approvalPolicy", "approvalsReviewer"}.intersection(params)
    assert set(params["config"]["mcp_servers"]) == {"orchestrator", "pc"}
    assert "local-test" not in json.dumps(params)
    reply = {"id": "thread", "result": {"thread": {"id": "session"}}}
    client.observe(json.dumps(reply))
    await provider.on_event(chat, proc, reply, None)
    turn = json.loads(client.prepare(proc.run.inputs[-1]["data"]))
    assert turn["params"]["input"][1]["url"].startswith("data:image/png;base64,")
    for extra in ({"sandboxPolicy": {}}, {"threadId": "other"}):
        try:
            client.prepare(json.dumps({**turn, "params": {**turn["params"], **extra}}))
            raise AssertionError("accepted an override")
        except ValueError:
            pass
    request = {"method": "item/commandExecution/requestApproval", "id": 6, "params": {"turnId": "turn"}}
    questions = chat.turn_state["pc_questions"] = {}
    await provider.on_event(chat, proc, request, questions.__setitem__)
    chat.turn_state["seen"] = {"item"}
    await proc.handled(chat.turn_state)
    proc.finish(0)
    restored = pc_link.restore(chat)
    assert restored.turn_state["seen"] == {"item"} and restored.open_asks[0][0] == "turn:6"
    restored.finish(0)
    return chat


async def desktop(cfg, pc, chat):
    async def listed():
        return {"chats": [{"desktop_id": "codex:session", "session_id": "session", "folder": pc["folder"],
                           "updated_at": 1, "title": "desktop test"}], "pc": pc}

    req = SimpleNamespace(path_params={"device_id": pc["device_id"], "session_id": "session"}, json=listed)
    reply = await runner.pc_codex_list(req)
    assert "session" in json.loads(reply.body)["seen"] and len(runner.chats) == 1
    assert not json.loads((await runner.pc_desktop_list(SimpleNamespace(path_params=req.path_params,
                                  json=AsyncMock(return_value={"chats": []})))).body)["ours"]
    turns = [{"id": "new", "status": "completed", "items": [
        {"type": "userMessage", "content": [{"type": "text", "text": "user"}]},
        {"type": "commandExecution", "command": "hidden"},
        {"type": "agentMessage", "text": "answer"}]}, {"id": "old", "status": "completed", "items": []}]
    history = codex_desktop.CodexChats(cfg)
    with patch.object(codex_desktop, "call") as send:
        chat.meta["desktop_seen"] = "old"
        read = lambda *args, **kwargs: {"data": turns}
        assert history._send_new(read, "session", "old") == "new"
        body = send.call_args.args[-1]
        assert "hidden" not in str(body) and len(body["entries"]) == 2
        req.json = AsyncMock(return_value=body)
        assert (await runner.pc_desktop_entries(req)).status_code == 200
        assert (await runner.pc_desktop_entries(req)).status_code == 409
        assert chat.meta["desktop_seen"] == "new"
        turns[0]["status"] = "inProgress"
        assert history._send_new(read, "session", "old") is None and send.call_count == 1


async def tasks(pc):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("hello", b"world")
    src = {}
    for provider, model, effort in [("codex", "gpt-6-luna", "high"), ("claude", "sonnet", "low")]:
        chat, err, _ = runner.do_create_chat({"kind": "pc", "pc": pc, "provider": provider, "model": model, "effort": effort})
        assert chat, err
        src[provider] = chat.id

    async def task(**override):
        body = {"from_chat": src["codex"], "root": str(base), "brief": "test", "pc": pc,
                "zip": base64.b64encode(data.getvalue()).decode(), **override}
        return await runner.create_pc_task(SimpleNamespace(json=AsyncMock(return_value=body)))

    with patch.object(runner, "start_turn", AsyncMock()) as start:
        assert (await task(provider="claude")).status_code == 403
        assert (await task(from_chat=src["claude"], provider="codex")).status_code == 403
        assert (await task(from_chat="missing")).status_code == 400
        assert (await task(model="sonnet")).status_code == 400
        start.assert_not_called()
        for provider in src:
            result = json.loads((await task(from_chat=src[provider])).body)
            assert result["provider"] == provider
            for key in ("requested_model", "effort"):
                assert result[key] == runner.chats[src[provider]].meta[key]
        assert (await task(chat_id=result["id"])).status_code == 403
        changed = json.loads((await task(effort="low")).body)
        assert changed["requested_model"] == "gpt-6-luna" and changed["effort"] == "low"
        again = json.loads((await task(chat_id=changed["id"])).body)
        assert again["effort"] == "high"


async def main():
    cfg = Config(base)
    cfg.values.update(server="http://example.invalid", use_codex=True)
    pc = {"device_id": "device", "name": "PC", "folder": str(base), "inbox": str(cfg.inbox)}
    await controls()
    windows()
    with patch.object(runner, "CHATS_DIR", base), patch.dict(runner.chats, {}, clear=True):
        chat = await codex(cfg, pc)
        await desktop(cfg, pc, chat)
        await tasks(pc)
    print("PC controls, Codex transport, restart and desktop sync OK")


asyncio.run(main())
