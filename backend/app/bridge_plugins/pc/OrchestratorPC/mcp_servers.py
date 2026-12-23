"""The MCP servers set up in Claude Desktop on this PC (Claude Code does not read
them by itself). Read again for each turn, so a change there needs nothing here;
the keys in them never leave this PC.
"""
import json
import os
import re
import shutil
from pathlib import Path

from desktop_chats import desktop_dirs

OURS = ("orchestrator", "pc")  # names the companion itself uses
HOME = Path.home()


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text("utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _fill(value, names: dict):
    """Put the values in place of ${name}; a list alone in args becomes several."""
    if isinstance(value, dict):
        return {k: _fill(v, names) for k, v in value.items()}
    if isinstance(value, list):
        out = []
        for item in value:
            whole = re.fullmatch(r"\$\{([^}]+)\}", item) if isinstance(item, str) else None
            many = names.get(whole[1]) if whole else None
            out += many if isinstance(many, list) else [_fill(item, names)]
        return out
    if isinstance(value, str):
        return re.sub(r"\$\{([^}]+)\}", lambda m: names[m[1]] if isinstance(names.get(m[1]), str) else m[0], value)
    return value


def _text(value):
    if isinstance(value, list):
        return [str(v) for v in value]
    return str(value).lower() if isinstance(value, bool) else str(value)


def _extension(folder: Path, settings: dict) -> dict | None:
    """The launch of an extension installed in Claude Desktop with a button."""
    manifest = _read(folder / "manifest.json")
    server = manifest.get("server") or {}
    launch = dict(server.get("mcp_config") or {})
    own = (launch.pop("platform_overrides", None) or {}).get("win32") or {}
    launch = {**launch, **own, "env": {**(launch.get("env") or {}), **(own.get("env") or {})}}
    if not launch.get("command"):
        if server.get("type") != "uv" or not server.get("entry_point"):
            return None
        launch.update(command="uv", args=["run", server["entry_point"]])
    base = {"__dirname": str(folder), "HOME": str(HOME), "DESKTOP": str(HOME / "Desktop"), "DOCUMENTS": str(HOME / "Documents"),
            "DOWNLOADS": str(HOME / "Downloads"), "pathSeparator": os.sep, "/": os.sep}
    values = {k: o["default"] for k, o in (manifest.get("user_config") or {}).items() if o.get("default") is not None}
    values.update(settings.get("userConfig") or {})
    names = {**base, **{f"user_config.{k}": _fill(_text(v), base) for k, v in values.items()}}
    launch = _fill({k: launch[k] for k in ("command", "args", "env") if k in launch}, names)
    if not Path(launch["command"]).is_absolute() and (folder / launch["command"]).is_file():
        launch["command"] = str(folder / launch["command"])
    if server.get("type") == "uv" and Path(launch["command"]).stem.lower() == "uv":
        # Desktop starts these in the extension's folder; Claude Code starts all in the chat's.
        if not any(re.match(r"--(directory|project)\b", a) for a in launch.get("args") or []):
            launch["args"] = ["--directory", str(folder), *(launch.get("args") or [])]
        if (folder / ".venv").is_dir():  # Desktop's, maybe in use: run it as it is, don't update it
            launch["env"].setdefault("UV_NO_SYNC", "1")
    return launch


def problem(launch: dict) -> str | None:
    """Why this server can't be started from here, if it can't."""
    text = json.dumps([launch.get("args"), launch.get("env")])
    if "__encrypted__" in text:
        return "its key is locked inside Claude Desktop"
    if "${user_config." in text:
        return "it is not fully set up in Claude Desktop"
    if launch.get("command") and not shutil.which(launch["command"]):
        return f"the program {launch['command']} is not installed on this PC"
    return None


def desktop_servers() -> dict[str, dict]:
    """name -> definition for every server found."""
    found: dict[str, dict] = {}

    def add(name: str, launch) -> None:
        name = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-")
        if name and name not in OURS and isinstance(launch, dict) and (launch.get("command") or launch.get("url")):
            found.setdefault(name, launch)

    for folder in desktop_dirs():
        for name, launch in (_read(folder / "claude_desktop_config.json").get("mcpServers") or {}).items():
            add(name, launch)
        for ext in sorted((folder / "Claude Extensions").glob("*/manifest.json")):
            settings = _read(folder / "Claude Extensions Settings" / f"{ext.parent.name}.json")
            if settings.get("isEnabled") is not False:
                add(_read(ext).get("name") or ext.parent.name, _extension(ext.parent, settings))
    return found


def usable() -> dict[str, dict]:
    return {name: launch for name, launch in desktop_servers().items() if not problem(launch)}
