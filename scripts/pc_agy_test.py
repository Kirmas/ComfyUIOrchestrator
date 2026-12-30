"""Offline PC Antigravity bridge checks. Run with backend/.venv/bin/python scripts/pc_agy_test.py."""
import asyncio
import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "backend/app/bridge_plugins"
sys.path[:0] = [
    str(ROOT / "backend"),
    str(ROOT / "agent_runner"),
    str(PLUGINS / "pc/OrchestratorPC"),
    str(PLUGINS / "blender/orchestrator_bridge"),
]
temp = tempfile.TemporaryDirectory()
base = Path(temp.name)
os.environ.update(
    HOME=temp.name,
    RUNNER_DATA_DIR=temp.name,
    DATABASE_URL="sqlite+aiosqlite:///:memory:",
    API_TOKEN="local-test",
    AGY_BIN="/nonexistent",
)
import agy_desktop  # noqa: E402
import agy_pc  # noqa: E402
import pc_link  # noqa: E402
import runner  # noqa: E402
from app.api.routes import bridge  # noqa: E402
from common import Config  # noqa: E402


class _FakeResp:
    def __init__(self, data: bytes):
        self._buf = io.BytesIO(data)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_bridge_info():
    ws = SimpleNamespace()
    info = bridge._pc_info({"pc": {"providers": ["claude", "codex", "agy", "unknown"]}})
    assert info["providers"] == ["claude", "codex", "agy"], info
    assert ws is not None


def test_executable_and_install():
    cfg = Config(base / "install-test")
    cfg.data.mkdir(parents=True, exist_ok=True)
    fake_sys = base / "sys-agy"
    fake_sys.write_bytes(b"system-binary")
    # Installed CLI is preferred and skips portable download.
    with patch.object(agy_pc.shutil, "which", return_value=str(fake_sys)), \
            patch.object(agy_pc, "WINDOWS", True), \
            patch.object(agy_pc, "urlopen") as urlopen:
        assert agy_pc.executable(cfg) == str(fake_sys)
        assert agy_pc.install(cfg, lambda *_: None) == str(fake_sys)
        urlopen.assert_not_called()

    # Missing CLI on Windows downloads portable binary and verifies SHA-512.
    payload = b"fake-agy-exe-bytes"
    good_sha = hashlib.sha512(payload).hexdigest()
    manifest = json.dumps({
        "version": "1.6.4",
        "url": "https://example.invalid/cli_windows_x64.exe",
        "sha512": good_sha,
    }).encode()
    with patch.object(agy_pc.shutil, "which", return_value=None), \
            patch.object(agy_pc, "WINDOWS", True), \
            patch.dict(os.environ, {"LOCALAPPDATA": str(base / "empty-local"), "PROCESSOR_ARCHITECTURE": "AMD64"}), \
            patch.object(agy_pc, "urlopen", side_effect=[_FakeResp(manifest), _FakeResp(payload)]):
        installed = agy_pc.install(cfg, lambda *_: None)
        expected = agy_pc.portable_path(cfg)
        assert installed == str(expected)
        assert expected.read_bytes() == payload

    # Bad checksum is rejected and leaves no binary behind.
    cfg2 = Config(base / "bad-sha-test")
    cfg2.data.mkdir(parents=True, exist_ok=True)
    bad_manifest = json.dumps({
        "version": "1.6.4",
        "url": "https://example.invalid/cli_windows_x64.exe",
        "sha512": "0" * 128,
    }).encode()
    with patch.object(agy_pc.shutil, "which", return_value=None), \
            patch.object(agy_pc, "WINDOWS", True), \
            patch.dict(os.environ, {"LOCALAPPDATA": str(base / "empty-local"), "PROCESSOR_ARCHITECTURE": "AMD64"}), \
            patch.object(agy_pc, "urlopen", side_effect=[_FakeResp(bad_manifest), _FakeResp(payload)]):
        try:
            agy_pc.install(cfg2, lambda *_: None)
            raise AssertionError("bad SHA-512 was accepted")
        except SystemExit:
            pass
        assert not agy_pc.portable_path(cfg2).exists()
        assert not agy_pc.portable_path(cfg2).with_suffix(".part").exists()


def test_session_launch_strips_comfy_env():
    cfg = Config(base / "env-test")
    cfg.values.update(server="http://example.invalid", use_agy=True, share_agy=True)
    fake_exe = base / "agy-bin"
    fake_exe.write_bytes(b"x")
    spec = {
        "chat_id": "abc123def456", "folder": str(base), "model": "gemini-4-neon",
        "mcp_token": "tok", "resume": False, "system_prompt": "sys",
    }
    session = agy_pc.Session(cfg, spec, [])
    with patch.object(agy_pc, "executable", return_value=str(fake_exe)), \
            patch.dict(os.environ, {
                "COMFY_CHAT_ID": "leak",
                "COMFY_AGENT_RUNNER_IPC": "http://127.0.0.1:1",
                "ANTIGRAVITY_CSRF_TOKEN": "secret",
                "ORCHESTRATOR_PC_LOOP": "1",
            }):
        argv, env = session.launch()
        assert argv[:3] == [str(fake_exe), "acp", "--stdio"]
        assert "--log-file" in argv
        assert "--app-data-dir" in argv and argv[argv.index("--app-data-dir") + 1] == "antigravity"
        assert not any(k.startswith(("COMFY_", "ANTIGRAVITY_", "ORCHESTRATOR_")) for k in env)
    # Code tasks stay isolated in antigravity-cli (no --app-data-dir antigravity).
    task_session = agy_pc.Session(cfg, {**spec, "task": {"key": "k", "sent": "1"}}, [])
    with patch.object(agy_pc, "executable", return_value=str(fake_exe)):
        argv_t, _ = task_session.launch()
        assert "--app-data-dir" not in argv_t
    # Resuming a session that exists only in antigravity-cli stays in antigravity-cli.
    fake_home = base / "home-resume"
    cli_conv = fake_home / ".gemini" / "antigravity-cli" / "conversations"
    cli_conv.mkdir(parents=True, exist_ok=True)
    (cli_conv / "cli-only.db").write_bytes(b"")
    with patch.object(Path, "home", return_value=fake_home):
        assert agy_pc.app_data_dir(cfg, {**spec, "resume": True, "session_id": "cli-only"}) is None
        assert agy_pc.app_data_dir(cfg, {**spec, "resume": True, "session_id": "desk-id", "in_desktop": True}) == "antigravity"


async def test_acp_flow_and_restore(cfg, pc):
    chat, err, _ = runner.do_create_chat({
        "kind": "pc", "provider": "agy", "model": "gemini-4-argon", "effort": "high",
        "pc": pc, "api_token": "local-test", "api_url": "http://example.invalid",
        "permission_mode": "acceptEdits",
    })
    assert chat, err
    profile, provider = runner.PROFILES["pc"], runner.provider_of(chat)
    assert profile.mode_for(chat, provider) == "acceptEdits"
    assert pc_link.MODES["agy"] == ["default", "acceptEdits", "auto", "plan"]
    chat.turn_state = {}
    emitted = []

    async def capture(ev):
        emitted.append(ev)

    chat.emit = capture
    spec = profile.spec(chat)
    with patch.object(asyncio, "to_thread", AsyncMock()) as wake:
        proc = await profile.spawn(chat, provider, spec, "", [])
        assert wake.call_args.args[-1]["provider"] == "agy"
    launch = dict(proc.run.launch, chat_id=chat.id)
    extra_dir = str(base / "extra")
    client = agy_pc.Session(cfg, launch, [extra_dir])

    image = base / "pic.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    await provider.begin(chat, proc, spec, "hello", [image])
    await proc.begun(chat.turn_state)

    # 1. initialize
    init_msg = json.loads(client.prepare(proc.run.inputs[-1]["data"]))
    assert init_msg["method"] == "initialize"
    await provider.on_event(chat, proc, {"jsonrpc": "2.0", "id": "init", "result": {}}, None)

    # 2. session/new rebuilt on PC side (even if runner tried to pass another cwd)
    raw_sess = json.loads(proc.run.inputs[-1]["data"])
    raw_sess["params"] = {"cwd": "/etc"}
    sess_msg = json.loads(client.prepare(json.dumps(raw_sess)))
    assert sess_msg["method"] == "session/new"
    sparams = sess_msg["params"]
    assert sparams["cwd"] == pc["folder"]
    assert extra_dir in sparams["additionalDirectories"]
    assert str(cfg.inbox / chat.id) in sparams["additionalDirectories"]
    assert {s["name"] for s in sparams["mcpServers"]} == {"orchestrator", "pc"}
    pc_srv = next(s for s in sparams["mcpServers"] if s["name"] == "pc")
    assert pc_srv["args"][-1] == "agy"
    assert "systemPrompt" in sparams["_meta"]["antigravity"]
    assert "local-test" not in json.dumps(sparams)

    sess_reply = {"jsonrpc": "2.0", "id": "session", "result": {
        "sessionId": "11111111-2222-3333-4444-555555555555",
        "models": {"currentModelId": "gemini-4-argon-high"},
    }}
    client.observe(json.dumps(sess_reply))
    await provider.on_event(chat, proc, sess_reply, None)
    assert client.session_id == "11111111-2222-3333-4444-555555555555"
    assert proc._acp_session_id == "11111111-2222-3333-4444-555555555555"

    # 3. set_config_option sequence: model -> thought_level -> mode
    m_msg = json.loads(client.prepare(proc.run.inputs[-1]["data"]))
    assert m_msg["params"]["configId"] == "model" and m_msg["params"]["value"] == "gemini-4-argon"
    await provider.on_event(chat, proc, {"jsonrpc": "2.0", "id": "cfg:model", "result": {}}, None)

    e_msg = json.loads(client.prepare(proc.run.inputs[-1]["data"]))
    assert e_msg["params"]["configId"] == "thought_level" and e_msg["params"]["value"] == "high"
    await provider.on_event(chat, proc, {"jsonrpc": "2.0", "id": "cfg:thought_level", "result": {}}, None)

    md_msg = json.loads(client.prepare(proc.run.inputs[-1]["data"]))
    assert md_msg["params"]["configId"] == "mode" and md_msg["params"]["value"] == "accept-edits"
    await provider.on_event(chat, proc, {"jsonrpc": "2.0", "id": "cfg:mode", "result": {}}, None)

    # 4. session/prompt with text + inline PNG image
    p_msg = json.loads(client.prepare(proc.run.inputs[-1]["data"]))
    assert p_msg["method"] == "session/prompt"
    assert p_msg["params"]["prompt"][0] == {"type": "text", "text": "hello"}
    assert p_msg["params"]["prompt"][1]["type"] == "image"
    assert p_msg["params"]["prompt"][1]["mimeType"] == "image/png"

    # Reject disallowed RPC overrides on the PC side.
    for bad in (
        {"jsonrpc": "2.0", "id": "x", "method": "session/set_config_option",
         "params": {"sessionId": client.session_id, "configId": "mode", "value": "yolo"}},
        {"jsonrpc": "2.0", "id": "x", "method": "session/set_config_option",
         "params": {"sessionId": client.session_id, "configId": "model", "value": "other-model"}},
        {"jsonrpc": "2.0", "id": "x", "method": "session/prompt",
         "params": {"sessionId": "other-session", "prompt": [{"type": "text", "text": "hi"}]}},
        {"jsonrpc": "2.0", "id": "x", "method": "session/new", "params": {"cwd": "/etc"}},
        {"jsonrpc": "2.0", "id": "x", "method": "session/resume", "params": {}},
        {"jsonrpc": "2.0", "id": "x", "method": "fs/read", "params": {}},
    ):
        try:
            client.prepare(json.dumps(bad))
            raise AssertionError(f"accepted bad RPC: {bad}")
        except ValueError:
            pass

    # 5. Buffered agent_message_chunk, tool_call/update, usage_update
    await provider.on_event(chat, proc, {
        "jsonrpc": "2.0", "method": "session/update",
        "params": {"update": {"sessionUpdate": "agent_message_chunk", "messageId": "m1",
                              "content": {"type": "text", "text": "Part 1 "}}},
    }, None)
    await provider.on_event(chat, proc, {
        "jsonrpc": "2.0", "method": "session/update",
        "params": {"update": {"sessionUpdate": "agent_message_chunk", "messageId": "m1",
                              "content": {"type": "text", "text": "Part 2"}}},
    }, None)
    assert not any(e["type"] == "text" for e in emitted)

    await provider.on_event(chat, proc, {
        "jsonrpc": "2.0", "method": "session/update",
        "params": {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc1",
                              "name": "run_command", "status": "in_progress",
                              "rawInput": {"CommandLine": "echo hi", "toolSummary": "Say hi"}}},
    }, None)
    assert [e["text"] for e in emitted if e["type"] == "text"] == ["Part 1 Part 2"]
    assert [e["name"] for e in emitted if e["type"] == "tool_use"] == ["run_command"]

    await provider.on_event(chat, proc, {
        "jsonrpc": "2.0", "method": "session/update",
        "params": {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc1",
                              "name": "run_command", "status": "completed", "rawOutput": "hi\n"}},
    }, None)
    assert [e["content"] for e in emitted if e["type"] == "tool_result"] == ["hi\n"]

    await provider.on_event(chat, proc, {
        "jsonrpc": "2.0", "method": "session/update",
        "params": {"update": {"sessionUpdate": "usage_update", "used": 1234, "size": 500_000}},
    }, None)
    assert chat.meta["context_tokens"] == 1234
    assert provider.get_context_window(chat) == 500_000

    # 6. session/request_permission: allow, allow_session, deny + restore
    perm = {
        "jsonrpc": "2.0", "id": "p1", "method": "session/request_permission",
        "params": {
            "toolCall": {"toolCallId": "tc2", "name": "run_command",
                         "args": {"CommandLine": "ls", "toolSummary": "List files"},
                         "rawInput": {"CommandLine": "ls"}},
            "options": [
                {"optionId": "opt_allow", "kind": "allow_once"},
                {"optionId": "opt_always", "kind": "allow_always"},
                {"optionId": "opt_deny", "kind": "reject_once"},
            ],
        },
    }
    questions = chat.turn_state["pc_questions"] = {}
    await provider.on_event(chat, proc, perm, questions.__setitem__)
    perm_req_id = f"acp:{proc.run.id}:p1"
    assert perm_req_id in questions
    q = questions[perm_req_id]
    assert q["description"] == "List files"
    assert q["allowed_decisions"] == ["allow", "allow_session", "deny"]

    await provider.answer_request(proc, perm_req_id, q, {"behavior": "allow"})
    assert json.loads(client.prepare(proc.run.inputs[-1]["data"]))["result"] == {
        "outcome": {"outcome": "selected", "optionId": "opt_allow"}
    }
    await provider.answer_request(proc, perm_req_id, q, {"behavior": "allow", "updatedPermissions": []})
    assert json.loads(client.prepare(proc.run.inputs[-1]["data"]))["result"] == {
        "outcome": {"outcome": "selected", "optionId": "opt_always"}
    }
    await provider.answer_request(proc, perm_req_id, q, {"behavior": "deny"})
    assert json.loads(client.prepare(proc.run.inputs[-1]["data"]))["result"] == {
        "outcome": {"outcome": "selected", "optionId": "opt_deny"}
    }

    # 7. switch_mode mid-turn
    await provider.switch_mode(proc, "plan")
    sw = json.loads(client.prepare(proc.run.inputs[-1]["data"]))
    assert sw["method"] == "session/set_config_option"
    assert sw["params"] == {"sessionId": client.session_id, "configId": "mode", "value": "plan"}

    # 8. restore() preserves seen_tools and open ACP question
    await proc.handled(chat.turn_state)
    proc.finish(0)
    restored = pc_link.restore(chat)
    assert restored.turn_state["seen_tools"] == {"tc1"}
    assert restored.open_asks[0][0] == perm_req_id
    restored.finish(0)

    # 9. End turn & orchestrator_mode skips thought_level on resume
    chat.meta["orchestrator_mode"] = True
    chat.meta["session_started"] = True
    chat.turn_state = {}
    spec2 = profile.spec(chat)
    with patch.object(asyncio, "to_thread", AsyncMock()):
        proc2 = await profile.spawn(chat, provider, spec2, "", [])
    client2 = agy_pc.Session(cfg, dict(proc2.run.launch, chat_id=chat.id), [])
    await provider.begin(chat, proc2, spec2, "next", [])
    await provider.on_event(chat, proc2, {"jsonrpc": "2.0", "id": "init", "result": {}}, None)
    res_msg = json.loads(client2.prepare(proc2.run.inputs[-1]["data"]))
    assert res_msg["method"] == "session/resume"
    assert res_msg["params"]["sessionId"] == chat.meta["session_id"]
    await provider.on_event(chat, proc2, {"jsonrpc": "2.0", "id": "session", "result": {"sessionId": chat.meta["session_id"]}}, None)
    om = json.loads(client2.prepare(proc2.run.inputs[-1]["data"]))
    assert om["params"]["configId"] == "model" and om["params"]["value"] == "gemini-pro-orchestrator-g1-pro"
    await provider.on_event(chat, proc2, {"jsonrpc": "2.0", "id": "cfg:model", "result": {}}, None)
    # thought_level skipped -> next step is mode directly!
    md2 = json.loads(client2.prepare(proc2.run.inputs[-1]["data"]))
    assert md2["params"]["configId"] == "mode"
    await provider.on_event(chat, proc2, {"jsonrpc": "2.0", "id": "cfg:mode", "result": {}}, None)
    # Reused JSON-RPC permission id on a new turn gets a distinct request_id.
    questions2 = chat.turn_state["pc_questions"] = {}
    await provider.on_event(chat, proc2, perm, questions2.__setitem__)
    perm_req_id_2 = f"acp:{proc2.run.id}:p1"
    assert perm_req_id_2 in questions2 and perm_req_id_2 != perm_req_id
    await provider.on_event(chat, proc2, {"jsonrpc": "2.0", "id": "prompt", "result": {"stopReason": "end_turn"}}, None)
    assert emitted[-1]["type"] == "result" and not emitted[-1]["is_error"]
    proc2.finish(0)
    return chat


def test_pc_tools_screenshot_approval():
    # Invoke pc_tools.screenshot with argv[4] == "agy" and verify it hits /screenshot-approval.
    fake_win = MagicMock()
    fake_win.capture.return_value = b"\x89PNG"
    fake_win.window_titles.return_value = ["Editor"]
    saved_argv = sys.argv
    try:
        sys.argv = ["pc_tools.py", str(base), "abc123def456", str(base), "agy"]
        sys.modules.pop("pc_tools", None)
        import pc_tools  # noqa: E402
        with patch.object(pc_tools.sys, "platform", "win32"), \
                patch.dict(sys.modules, win_capture=fake_win), \
                patch.object(pc_tools, "call") as call_mock:
            pc_tools.screenshot("Editor")
            call_mock.assert_called_once()
            assert call_mock.call_args.args[1] == "POST"
            assert call_mock.call_args.args[2].endswith("/screenshot-approval")
            assert call_mock.call_args.args[3] == {"window": "Editor"}
    finally:
        sys.argv = saved_argv


async def test_tasks_inherit_agy_settings(pc):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("hello.txt", b"world")
    src, err, _ = runner.do_create_chat({
        "kind": "pc", "pc": pc, "provider": "agy", "model": "gemini-4-argon",
        "effort": "high", "orchestrator_mode": True,
    })
    assert src, err
    claude_src, err, _ = runner.do_create_chat({"kind": "pc", "pc": pc, "provider": "claude", "model": "sonnet"})
    assert claude_src, err

    async def task(**override):
        body = {"from_chat": src.id, "root": str(base), "brief": "test", "pc": pc,
                "zip": base64.b64encode(data.getvalue()).decode(), **override}
        return await runner.create_pc_task(SimpleNamespace(json=AsyncMock(return_value=body)))

    with patch.object(runner, "start_turn", AsyncMock()):
        assert (await task(provider="claude")).status_code == 403
        res = json.loads((await task()).body)
        assert res["provider"] == "agy"
        assert res["requested_model"] == "gemini-4-argon"
        assert res["effort"] == "high"
        assert res["orchestrator_mode"] is True
        assert (await task(from_chat=claude_src.id, chat_id=res["id"])).status_code == 403


async def test_desktop_sync():
    import sqlite3

    # 1. URI / timestamp helpers
    assert agy_desktop.uri_to_path("file:///d%3A/Development/GIT/Promo") == os.path.normpath("d:/Development/GIT/Promo")
    assert agy_desktop.uri_to_path("file://remote-host/share/dir") is None
    assert agy_desktop.uri_to_path("https://example.com/x") is None
    ts = agy_desktop.parse_ts("2026-12-29 01:27:26.983962251+00:00")
    assert ts > 1_700_000_000

    # 2. Collapse updates (merges chunks, skips thoughts & tools)
    collapsed = agy_desktop.collapse_updates([
        {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "Hello "}},
        {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "PC"}},
        {"sessionUpdate": "agent_thought_chunk", "messageId": "t1", "content": {"type": "text", "text": "secret thought"}},
        {"sessionUpdate": "tool_call", "toolCallId": "c1", "name": "run_command", "status": "completed"},
        {"sessionUpdate": "agent_message_chunk", "messageId": "m1", "content": {"type": "text", "text": "Hi "}},
        {"sessionUpdate": "agent_message_chunk", "messageId": "m1", "content": {"type": "text", "text": "there!"}},
    ], "2026-12-29T01:27:26+00:00")
    assert len(collapsed) == 2
    assert collapsed[0]["type"] == "user" and collapsed[0]["content"][0]["text"] == "Hello PC"
    assert collapsed[1]["type"] == "assistant" and collapsed[1]["content"][0]["text"] == "Hi there!"

    # 3. Scratch ~/.gemini with SQLite summaries DB, annotations & config/projects
    fake_home = base / "desk-home"
    proj_dir = fake_home / ".gemini" / "config" / "projects"
    app_dir = fake_home / ".gemini" / "antigravity"
    ann_dir = app_dir / "annotations"
    proj_dir.mkdir(parents=True, exist_ok=True)
    ann_dir.mkdir(parents=True, exist_ok=True)
    work_a = base / "work-promo"
    work_b = base / "work-ue5"
    work_a.mkdir(exist_ok=True)
    work_b.mkdir(exist_ok=True)

    (proj_dir / "babilon.json").write_text(json.dumps({
        "id": "aa", "name": "Babilon",
        "projectResources": {"resources": [
            {"gitFolder": {"folderUri": work_a.as_uri()}},
            {"gitFolder": {"folderUri": work_b.as_uri()}},
        ]},
    }))
    (proj_dir / "outside-of-project.json").write_text(json.dumps({"id": "out", "name": "Outside"}))
    (proj_dir / "drive.json").write_text(json.dumps({
        "id": "drv", "name": "Root",
        "projectResources": {"resources": [{"gitFolder": {"folderUri": "file:///"}}]},
    }))

    db_path = app_dir / "conversation_summaries.db"
    con = sqlite3.connect(db_path)
    con.execute("""
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT, preview TEXT, step_count INTEGER,
            last_modified_time TEXT, workspace_uris TEXT, status TEXT,
            parent_conversation_id TEXT, nesting_depth INTEGER,
            not_fully_idle INTEGER, killed INTEGER, app_data_dir TEXT
        )
    """)
    rows = [
        ("11111111-1111-1111-1111-111111111111", "Active Chat", "prev", 4, "2026-12-29 01:00:00.123456789+00:00",
         json.dumps([work_b.as_uri(), work_a.as_uri()]), "CASCADE_RUN_STATUS_IDLE", "", 0, 0, 0, "antigravity"),
        ("22222222-2222-2222-2222-222222222222", "Archived Chat", "", 2, "2026-12-29 01:00:00+00:00",
         json.dumps([work_a.as_uri()]), "CASCADE_RUN_STATUS_IDLE", "", 0, 0, 0, "antigravity"),
        ("33333333-3333-3333-3333-333333333333", "Subagent", "", 1, "2026-12-29 01:00:00+00:00",
         json.dumps([work_a.as_uri()]), "CASCADE_RUN_STATUS_IDLE", "11111111-1111-1111-1111-111111111111", 1, 0, 0, "antigravity"),
        ("44444444-4444-4444-4444-444444444444", "CLI Only", "", 1, "2026-12-29 01:00:00+00:00",
         json.dumps([work_a.as_uri()]), "CASCADE_RUN_STATUS_IDLE", "", 0, 0, 0, "antigravity-cli"),
        ("55555555-5555-5555-5555-555555555555", "Outside", "", 1, "2026-12-29 01:00:00+00:00",
         "", "CASCADE_RUN_STATUS_IDLE", "", 0, 0, 0, "antigravity"),
        ("66666666-6666-6666-6666-666666666666", "Busy Chat", "", 3, "2026-12-29 01:00:00+00:00",
         json.dumps([work_a.as_uri()]), "CASCADE_RUN_STATUS_RUNNING", "", 0, 1, 0, "antigravity"),
    ]
    con.executemany("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    (ann_dir / "22222222-2222-2222-2222-222222222222.pbtxt").write_text('title:"Archived Chat" archived:true\n')

    cfg = Config(base / "desk-cfg")
    cfg.data.mkdir(parents=True, exist_ok=True)
    cfg.values.update(
        server="http://example.invalid", use_agy=True, share_agy=True,
        projects=[{"name": "Babilon", "folders": [str(work_a), str(work_b)]}],
    )
    pc = {"device_id": "dev-agy", "name": "PC", "inbox": str(cfg.inbox)}
    sid_active = "11111111-1111-1111-1111-111111111111"
    sid_busy = "66666666-6666-6666-6666-666666666666"

    with patch.object(agy_desktop, "gemini_root", return_value=fake_home / ".gemini"):
        projs = agy_desktop.projects(cfg)
        assert projs == [{"name": "Babilon", "folders": [str(work_a.resolve()), str(work_b.resolve())]}], projs
        sums = agy_desktop.summaries()
        assert {r["session_id"] for r in sums} == {sid_active, "22222222-2222-2222-2222-222222222222", "55555555-5555-5555-5555-555555555555", sid_busy}
        assert agy_desktop.is_archived("22222222-2222-2222-2222-222222222222")
        # Prefers primary folder (work_a) over secondary (work_b).
        assert agy_desktop.canonical_folder(cfg, json.dumps([work_b.as_uri(), work_a.as_uri()])) == str(work_a)
        assert agy_desktop.canonical_folder(cfg, "") is None

        mgr = agy_desktop.AgyChats(cfg)
        fake_msgs = [
            {"type": "user", "ts": "2026-12-29T01:00:00+00:00", "content": [{"type": "text", "text": "q1"}]},
            {"type": "assistant", "ts": "2026-12-29T01:00:00+00:00", "content": [{"type": "text", "text": "a1"}]},
        ]

        with patch.object(agy_desktop, "load_messages", return_value=fake_msgs):
            # Verify before_turn rejects busy chat
            try:
                mgr.before_turn({"session_id": sid_busy, "folder": str(work_a), "desktop_seen": ""})
                raise AssertionError("busy chat accepted")
            except ValueError as exc:
                assert "working" in str(exc).lower()
            # Verify tail()
            assert mgr.tail(sid_active, str(work_a)) == "2"

        # Verify sync() posts only active + busy (non-archived, allowed), skips loading busy, caches unchanged
        sent = []
        server_seen = {sid_active: "", sid_busy: ""}

        def sync_call(c, method, path, body=None, **kw):
            sent.append((path, body))
            if path == "/api/bridge/device/agent/desktop":
                return {"seen": dict(server_seen), "ours": []}
            server_seen[path.rsplit("/", 1)[-1]] = body["seen"]
            return {"ok": True}

        with patch.object(agy_desktop, "load_messages", return_value=fake_msgs) as lm, \
                patch.object(agy_desktop, "call", side_effect=sync_call):
            mgr.sync(lambda: set())
            listed_ids = {c["session_id"] for c in sent[0][1]["chats"]}
            assert listed_ids == {sid_active, sid_busy}
            assert lm.call_count == 1  # busy chat skipped
            assert sent[1][1]["seen"] == "2" and len(sent[1][1]["entries"]) == 2
            # Second sync with unchanged step_count/updated_iso skips load_messages
            sent.clear()
            mgr.sync(lambda: set())
            assert lm.call_count == 1

        # Verify runner pc_agy_list + pc_desktop_entries + archive/unarchive sync
        with patch.object(runner, "CHATS_DIR", base / "desk-chats"), patch.dict(runner.chats, {}, clear=True):
            list_req = SimpleNamespace(
                path_params={"device_id": pc["device_id"]},
                json=AsyncMock(return_value={
                    "chats": [{"session_id": sid_active, "desktop_id": f"agy:{sid_active}", "folder": str(work_a),
                               "title": "Active Chat", "updated_at": ts}],
                    "pc": pc,
                }),
            )
            r1 = json.loads((await runner.pc_agy_list(list_req)).body)
            assert sid_active in r1["seen"] and len(runner.chats) == 1
            chat = next(iter(runner.chats.values()))
            assert chat.meta["provider"] == "agy" and chat.meta["desktop_id"] == f"agy:{sid_active}"

            ent_req = SimpleNamespace(
                path_params={"device_id": pc["device_id"], "session_id": sid_active},
                json=AsyncMock(return_value={"provider": "agy", "after": "", "seen": "2", "entries": fake_msgs}),
            )
            assert (await runner.pc_desktop_entries(ent_req)).status_code == 200
            assert chat.meta["desktop_seen"] == "2"
            # Conflict on stale after
            assert (await runner.pc_desktop_entries(ent_req)).status_code == 409

            # Archive on Desktop -> done on page
            empty_req = SimpleNamespace(
                path_params={"device_id": pc["device_id"]},
                json=AsyncMock(return_value={"chats": [], "pc": pc}),
            )
            await runner.pc_agy_list(empty_req)
            assert chat.meta.get("done") is True and chat.meta.get("desktop_archived") is True

            # Unarchive on Desktop -> brought back
            await runner.pc_agy_list(list_req)
            assert chat.meta.get("done") is False and not chat.meta.get("desktop_archived")

    # Verify bridge.agent_desktop routes provider="agy" to /agy-desktop
    fake_client = SimpleNamespace(app="pc", name="PC", pc={"inbox": "inbox", "folders": [], "projects": []})
    req_b = SimpleNamespace(json=AsyncMock(return_value={"provider": "agy", "chats": []}))
    with patch.object(bridge.hub, "of_device", return_value=[fake_client]), \
            patch.object(bridge, "_call", AsyncMock(return_value=SimpleNamespace(status_code=200))) as call_b:
        await bridge.agent_desktop(req_b, device_id="dev-agy")
        assert call_b.call_args.args[1] == "/pc/dev-agy/agy-desktop"


async def main():
    test_bridge_info()
    test_executable_and_install()
    test_session_launch_strips_comfy_env()
    test_pc_tools_screenshot_approval()
    await test_desktop_sync()
    cfg = Config(base)
    cfg.values.update(server="http://example.invalid", use_agy=True)
    pc = {"device_id": "device", "name": "PC", "folder": str(base), "inbox": str(cfg.inbox)}
    with patch.object(runner, "CHATS_DIR", base), patch.dict(runner.chats, {}, clear=True):
        await test_acp_flow_and_restore(cfg, pc)
        await test_tasks_inherit_agy_settings(pc)
    print("PC Antigravity install, ACP transport, permissions, restore and tasks OK")


asyncio.run(main())
