"""What the PC companion finds in (made-up) Claude Desktop files,
its question, and the command line that comes out.   python3 scripts/pc_mcp_servers_test.py"""
import builtins
import json
import os
import sys
import tempfile
from pathlib import Path

PLUGINS = Path(__file__).resolve().parents[1] / "backend/app/bridge_plugins"
tmp = Path(tempfile.mkdtemp())
os.environ.update(HOME=str(tmp), APPDATA=str(tmp / "Roaming"), LOCALAPPDATA=str(tmp / "Local"))
sys.path[:0] = [str(PLUGINS / "pc/OrchestratorPC"), str(PLUGINS / "blender/orchestrator_bridge")]
import companion  # noqa: E402
import mcp_servers  # noqa: E402
from common import Config  # noqa: E402


def put(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\ufeff" + json.dumps(data), "utf-8")  # Notepad's BOM


store = tmp / "Local/Packages/Claude_abc/LocalCache/Roaming/Claude"
put(tmp / "Roaming/Claude/claude_desktop_config.json", {"mcpServers": {
    "blender": {"command": "python3", "args": ["-m", "blender_mcp"], "env": {"KEY": "secret"}},
    "missing": {"command": "no-such-program"}, "pc": {"command": "python3"}}})
put(store / "claude_desktop_config.json", {"mcpServers": {"blender": {"command": "other"}}})
ext = store / "Claude Extensions"
put(ext / "a/manifest.json", {"name": "My Ext", "user_config": {"dirs": {"default": ["${HOME}/x"]}, "on": {"default": True}},
    "server": {"mcp_config": {"command": "node", "args": ["${__dirname}/i.js", "${user_config.dirs}"], "env": {"ON": "${user_config.on}"},
                              "platform_overrides": {"win32": {"command": "python3"}}}}})
put(store / "Claude Extensions Settings/a.json", {"isEnabled": True, "userConfig": {"dirs": ["D:/a", "D:/b"]}})
put(ext / "b/manifest.json", {"name": "off", "server": {"mcp_config": {"command": "python3"}}})
put(store / "Claude Extensions Settings/b.json", {"isEnabled": False})
put(ext / "c/manifest.json", {"name": "locked", "server": {"mcp_config": {"command": "python3", "env": {"K": "${user_config.k}"}}}})
put(store / "Claude Extensions Settings/c.json", {"userConfig": {"k": "__encrypted__:zz"}})
put(ext / "d/manifest.json", {"name": "uvext", "server": {"type": "uv", "entry_point": "s.py"}})
# like Blender's: says nothing of its folder, which Desktop starts it in and Claude Code doesn't
put(ext / "e/manifest.json", {"name": "uvrun", "server": {"type": "uv", "mcp_config": {"command": "uv", "args": ["run", "some-mcp"]}}})
(ext / "e/.venv").mkdir()
put(ext / "f/manifest.json", {"name": "uvown", "server": {"type": "uv", "mcp_config": {"command": "uv", "args": ["run", "--project=${__dirname}", "x"]}}})

have = mcp_servers.desktop_servers()
assert set(have) == {"blender", "missing", "My-Ext", "locked", "uvext", "uvrun", "uvown"}, have
assert have["blender"]["env"] == {"KEY": "secret"}
assert have["My-Ext"] == {"command": "python3", "args": [f"{ext}/a/i.js", "D:/a", "D:/b"], "env": {"ON": "true"}}, have["My-Ext"]
assert have["uvext"]["args"] == ["--directory", str(ext / "d"), "run", "s.py"] and not have["uvext"]["env"]
assert have["uvrun"] == {"command": "uv", "args": ["--directory", str(ext / "e"), "run", "some-mcp"], "env": {"UV_NO_SYNC": "1"}}, have["uvrun"]
assert have["uvown"]["args"] == ["run", f"--project={ext / 'f'}", "x"]
assert mcp_servers.problem(have["locked"]) and mcp_servers.problem(have["missing"]) and not mcp_servers.problem(have["blender"])

cfg = Config(tmp / "data")
cfg.save(server="http://s", claude="claude")
assert "CLAUDE_CONFIG_DIR" in companion.claude_env(cfg)
spec = {"run_id": "r", "chat_id": "c", "mcp_token": "t", "folder": "/x", "model": "m", "permission_mode": "default",
        "system_prompt": "p", "resume": False, "session_id": "s"}


def launch(answer: str):
    builtins.input = lambda _q: answer
    companion.ask_claude(cfg)
    args = companion.Turn(cfg, spec)._command(tmp)
    return args, set(json.loads(Path(args[args.index("--mcp-config") + 1]).read_text())["mcpServers"]), companion.claude_env(cfg)


args, servers, env = launch("")
assert servers - {"uvext", "uvrun", "uvown"} == {"blender", "My-Ext", "orchestrator", "pc"} and "--strict-mcp-config" not in args and "CLAUDE_CONFIG_DIR" not in env
assert args[args.index("--permission-mode") + 1] == "default" and "mcp__blender" not in args and "secret" not in cfg.path.read_text()
args, servers, env = launch("n")
assert servers == {"orchestrator", "pc"} and "--strict-mcp-config" in args and "CLAUDE_CONFIG_DIR" in env
print("ALL OK")
