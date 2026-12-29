"""The two Windows controls exposed by the companion. No remote arguments."""
import os
import subprocess
from pathlib import Path

from common import HERE

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
ENTRY = "OrchestratorPC"


def system_tool(name: str) -> str:
    return str(Path(os.environ["SystemRoot"]) / "System32" / name)


def _startup_command() -> str:
    # Keep the usual visible console and start.cmd's update loop.
    return f'"{system_tool("cmd.exe")}" /d /v:off /c ""{HERE / "start.cmd"}""'


def autostart() -> bool:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, ENTRY)
            return value == _startup_command()
    except FileNotFoundError:
        return False


def set_autostart(enabled: bool) -> None:
    import winreg

    if enabled == autostart():
        return
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            command = _startup_command()
            if len(command) > 260 or "%" in command:
                raise ValueError("Move Orchestrator PC to a shorter path without % first.")
            winreg.SetValueEx(key, ENTRY, 0, winreg.REG_SZ, command)
        else:
            winreg.DeleteValue(key, ENTRY)
    if autostart() != enabled:
        raise OSError("Windows did not change the startup setting.")


def shutdown() -> None:
    # A positive Windows timeout implies /f, which can discard unsaved work.
    result = subprocess.run([system_tool("shutdown.exe"), "/s", "/t", "0"],
                            capture_output=True, timeout=5)
    if result.returncode:
        raise OSError(f"Windows refused to shut down (code {result.returncode}).")
