"""Local Codex CLI setup and the app-server protocol used by PC chats."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from common import HERE, Config
from windows_pc import system_tool

MODES = ("desktop",)
TOKEN_ENV = "ORCH_MCP_TOKEN"


def executable(cfg: Config) -> str | None:
    if path := cfg.values.get("codex"):
        return shutil.which(path)
    if found := shutil.which("codex"):
        return found
    # The official installer updates PATH for the next console.
    if local := os.environ.get("LOCALAPPDATA"):
        path = Path(local) / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe"
        if path.is_file():
            return str(path)
    if os.name == "nt":
        # The Store app can ship its own CLI without putting it on PATH.
        try:
            result = subprocess.run([system_tool(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoProfile",
                                     "-NonInteractive", "-Command",
                                     "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                                     "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation"],
                                    capture_output=True, timeout=8)
            root = result.stdout.decode("utf-8", "replace").strip()
            bundled = Path(root) / "app" / "resources" / "codex.exe"
            if root and bundled.is_absolute() and bundled.is_file():
                return str(bundled)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def ready(cfg: Config) -> bool:
    if not cfg.values.get("use_codex", os.name == "nt") or not (exe := executable(cfg)):
        return False
    try:
        return subprocess.run([exe, "login", "status"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def setup(cfg: Config, ask) -> None:
    """Interactive only, in the PC's own console. Never transmit login data."""
    if not executable(cfg) and os.name == "nt":
        if ask("Install Codex CLI for this Windows user from chatgpt.com? [y/N]: ").lower() in ("y", "yes", "так"):
            subprocess.run([system_tool(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoProfile", "-Command",
                            "Invoke-RestMethod https://chatgpt.com/codex/install.ps1 | Invoke-Expression"])
    if not (exe := executable(cfg)):
        print("No Codex CLI found. Install it and run setup-codex.cmd again.")
    elif not ready(cfg):
        print("Sign in to Codex on this PC. Your login stays here.")
        subprocess.run([exe, "login"])


class Session:
    """Only pass the small set of RPCs that the runner needs. Workspace,
    approval policy, MCP processes and writable roots are set here on the PC."""

    def __init__(self, cfg: Config, spec: dict, other_folders: list[str]):
        self.cfg, self.spec = cfg, spec
        self.others = other_folders
        self.thread_id = spec.get("session_id") if spec.get("resume") else None

    def launch(self) -> tuple[list[str], dict]:
        if not self.cfg.values.get("use_codex", os.name == "nt") or not (exe := executable(self.cfg)):
            raise ValueError("Codex is not configured on this PC. Run setup-codex.cmd.")
        # Even for the npm .cmd shim, no paths, prompts or secrets go in argv.
        return [exe, "app-server", "--stdio", "-c", "features.default_mode_request_user_input=true"], {
            **os.environ, TOKEN_ENV: self.spec["mcp_token"],
        }

    def _config(self) -> dict:
        cfg, spec = self.cfg, self.spec
        tools = {"default_tools_approval_mode": "approve", "tool_timeout_sec": 900}
        return {
            "mcp_servers": {
                "orchestrator": {**tools, "url": f"{cfg.server}/mcp/", "bearer_token_env_var": TOKEN_ENV},
                "pc": {**tools, "command": sys.executable, "args": [
                    "-X", "utf8", str(HERE / "pc_tools.py"), str(cfg.data), spec["chat_id"], spec["folder"], "codex",
                ]},
            },
            **({"model_reasoning_effort": spec["effort"]} if spec.get("effort") else {}),
        }

    def observe(self, line: str) -> None:
        try:
            event = json.loads(line)
            if event.get("id") == "thread" and "result" in event:
                self.thread_id = event["result"]["thread"]["id"]
        except (ValueError, KeyError, TypeError, AttributeError):
            pass  # the runner reports malformed output

    def prepare(self, data: str) -> str:
        event = json.loads(data)
        method = event.get("method")
        if method is None and "id" in event and ("result" in event or "error" in event):
            return data  # an answer to a question or approval
        params = event.get("params") or {}
        if method in ("thread/start", "thread/resume"):
            spec = self.spec
            if method != ("thread/resume" if spec.get("resume") else "thread/start"):
                raise ValueError("Unexpected Codex session request")
            instructions = params["developerInstructions"]
            if self.others:
                instructions += "\nOther folders in this project: " + "; ".join(self.others)
            # Use the local Codex profile, including project config, MCP and
            # rules. Do not override its sandbox, writable roots or reviewer.
            event["params"] = {
                "model": spec["model"], "cwd": spec["folder"], "config": self._config(),
                "serviceTier": "priority" if spec.get("fast") else "default",
                "developerInstructions": instructions,
                **({"threadId": spec["session_id"], "excludeTurns": True} if spec.get("resume") else {}),
            }
        elif method in ("turn/start", "turn/steer", "thread/compact/start"):
            fields = {"threadId"}
            if method.startswith("turn/"):
                fields.add("input")
                for item in params["input"]:
                    if item.get("type") == "text" and set(item) == {"type", "text"}:
                        continue
                    if item.get("type") == "image" and set(item) == {"type", "url"} and item["url"].startswith("data:image/"):
                        continue
                    raise ValueError("Unsupported Codex input")
            if method == "turn/steer":
                fields.add("expectedTurnId")
            if not self.thread_id or params.get("threadId") != self.thread_id or set(params) != fields:
                raise ValueError("Invalid Codex turn or permission override")
        elif method not in ("initialize", "initialized"):
            raise ValueError("Unsupported Codex request")
        return json.dumps(event) + "\n"
