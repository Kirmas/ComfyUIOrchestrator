"""Local Antigravity CLI setup, optional portable download, and ACP stdio protocol.

If `agy` is already installed on this PC it is used directly without downloading
a portable copy. Otherwise, on Windows, the standalone `agy.exe` is fetched from
the official release manifest into `data\\bin\\agy.exe` and verified by SHA-512.
"""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.request import urlopen

from common import HERE, Config

MANIFEST_BASE = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests"
MODES = ("default", "acceptEdits", "auto", "plan")
ACP_MODE = {"default": "default", "acceptEdits": "accept-edits", "auto": "auto", "plan": "plan"}
ACP_MODE_VALUES = frozenset(ACP_MODE.values())
IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh|max)$")
SHA512_RE = re.compile(r"^[0-9a-f]{128}$")
WINDOWS = os.name == "nt"


def portable_path(cfg: Config) -> Path:
    return cfg.data / "bin" / ("agy.exe" if WINDOWS else "agy")


def system_executable(cfg: Config) -> str | None:
    if path := cfg.values.get("agy"):
        return shutil.which(path) or (path if Path(path).is_file() else None)
    if found := shutil.which("agy"):
        return found
    if WINDOWS:
        if local := os.environ.get("LOCALAPPDATA"):
            path = Path(local) / "agy" / "bin" / "agy.exe"
            if path.is_file():
                return str(path)
    else:
        path = Path.home() / ".local" / "bin" / "agy"
        if path.is_file():
            return str(path)
    return None


def executable(cfg: Config) -> str | None:
    if found := system_executable(cfg):
        return found
    portable = portable_path(cfg)
    return str(portable) if portable.is_file() else None


def _windows_platform() -> str:
    arch = (os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or platform.machine()).upper()
    if arch == "ARM64":
        return "windows_arm64"
    if arch in ("AMD64", "X86_64"):
        return "windows_amd64"
    sys.exit(f"Unsupported CPU architecture for Antigravity CLI: {arch or 'unknown'}")


def install(cfg: Config, log) -> str | None:
    """Use an existing CLI if present; otherwise download the portable Windows binary."""
    if exe := executable(cfg):
        return exe
    if not WINDOWS:
        return None
    plat = _windows_platform()
    with urlopen(f"{MANIFEST_BASE}/{plat}.json", timeout=30) as r:
        manifest = json.load(r)
    version = str(manifest.get("version") or "unknown")
    url = str(manifest.get("url") or "")
    sha512 = str(manifest.get("sha512") or "").strip().lower()
    if not url.startswith("https://"):
        sys.exit("Unexpected download URL in the Antigravity manifest.")
    if not SHA512_RE.fullmatch(sha512):
        sys.exit("Unexpected checksum in the Antigravity manifest.")
    target = portable_path(cfg)
    log(f"Downloading portable Antigravity CLI {version} (once)...")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp, digest, done = target.with_suffix(".part"), hashlib.sha512(), 0
    try:
        with urlopen(url, timeout=60) as r, tmp.open("wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                print(f"\r  {done >> 20} MB", end="", flush=True)
        print()
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if digest.hexdigest() != sha512:
        tmp.unlink(missing_ok=True)
        sys.exit("The downloaded Antigravity CLI is damaged (wrong SHA-512 checksum). Run setup-agy.cmd again.")
    tmp.replace(target)
    return str(target)


def logged_in(exe: str) -> bool:
    try:
        return subprocess.run(
            [exe, "login", "--status"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ready(cfg: Config) -> bool:
    if not cfg.values.get("use_agy", WINDOWS):
        return False
    exe = executable(cfg)
    return bool(exe and logged_in(exe))


def setup(cfg: Config, ask, log) -> None:
    """Interactive setup in the PC's own console. Never transmit login data."""
    if sys_exe := system_executable(cfg):
        print(f"Using installed Antigravity CLI: {sys_exe}")
    elif portable_path(cfg).is_file():
        print(f"Using portable Antigravity CLI: {portable_path(cfg)}")
    else:
        install(cfg, log)
    if not (exe := executable(cfg)):
        print("No Antigravity CLI found. Install it or run setup-agy.cmd on Windows.")
        return
    if logged_in(exe):
        print("Antigravity is already signed in on this PC.")
    else:
        print("Sign in to Antigravity on this PC. Your login stays here.")
        subprocess.run([exe, "login"])


def app_data_dir(cfg: Config, spec: dict) -> str | None:
    if spec.get("task"):
        return None
    if spec.get("in_desktop"):
        return "antigravity"
    if cfg.values.get("share_agy"):
        if spec.get("resume") and (sid := spec.get("session_id")):
            gemini = Path.home() / ".gemini"
            desk_db = gemini / "antigravity" / "conversations" / f"{sid}.db"
            cli_db = gemini / "antigravity-cli" / "conversations" / f"{sid}.db"
            if cli_db.is_file() and not desk_db.is_file():
                return None
        return "antigravity"
    return None


class Session:
    """Validate and reconstruct ACP JSON-RPC messages sent by the runner.

    Workspace folders, MCP endpoints/tokens, and system prompt additions are
    always assembled here on the PC so the runner cannot override them.
    """

    def __init__(self, cfg: Config, spec: dict, other_folders: list[str]):
        self.cfg, self.spec = cfg, spec
        self.others = other_folders
        self.session_id = spec.get("session_id") if spec.get("resume") else None

    def launch(self) -> tuple[list[str], dict]:
        if not self.cfg.values.get("use_agy", WINDOWS) or not (exe := executable(self.cfg)):
            raise ValueError("Antigravity is not configured on this PC. Run setup-agy.cmd.")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("COMFY_", "ANTIGRAVITY_", "ORCHESTRATOR_"))}
        argv = [exe, "acp", "--stdio", "--log-file", str(self.cfg.data / "agy_acp.log")]
        if adir := app_data_dir(self.cfg, self.spec):
            argv += ["--app-data-dir", adir]
        return argv, env

    def _mcp_servers(self) -> list[dict]:
        cfg, spec = self.cfg, self.spec
        return [
            {
                "name": "orchestrator",
                "type": "http",
                "url": f"{cfg.server}/mcp/",
                "headers": [{"name": "Authorization", "value": f"Bearer {spec['mcp_token']}"}],
            },
            {
                "name": "pc",
                "command": sys.executable,
                "args": ["-X", "utf8", str(HERE / "pc_tools.py"), str(cfg.data), spec["chat_id"], spec["folder"], "agy"],
                "env": [],
            },
        ]

    def _expected_model(self) -> str:
        spec = self.spec
        if orch := spec.get("orchestrator_model"):
            return orch
        return EFFORT_SUFFIX_RE.sub("", str(spec.get("model") or ""))

    def observe(self, line: str) -> None:
        try:
            event = json.loads(line)
            if event.get("id") == "session" and "result" in event:
                if sid := (event["result"] or {}).get("sessionId"):
                    self.session_id = sid
        except (ValueError, KeyError, TypeError, AttributeError):
            pass  # the runner reports malformed output

    def prepare(self, data: str) -> str:
        event = json.loads(data)
        if not isinstance(event, dict):
            raise ValueError("Invalid Antigravity message")
        method = event.get("method")
        if method is None and "id" in event and ("result" in event or "error" in event):
            if "result" in event and not isinstance(event["result"], dict):
                raise ValueError("Invalid Antigravity response")
            return json.dumps(event) + "\n"
        params = event.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ValueError("Invalid Antigravity params")
        if method == "initialize":
            event["params"] = {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "comfy_orchestrator", "version": "1"},
            }
        elif method in ("session/new", "session/resume"):
            spec = self.spec
            if method != ("session/resume" if spec.get("resume") else "session/new"):
                raise ValueError("Unexpected Antigravity session request")
            if self.session_id and not spec.get("resume"):
                raise ValueError("Antigravity session already started")
            prompt = str(spec.get("system_prompt") or "")
            if self.others:
                prompt += "\nThis folder is part of a project; its other folders, yours to use as well: " + "; ".join(self.others) + "\n"
            prompt += "\nWhen calling run_command, put the plain-language explanation for the person in toolSummary."
            rebuilt = {
                "cwd": spec["folder"],
                "additionalDirectories": list(dict.fromkeys([str(self.cfg.inbox / spec["chat_id"]), *self.others])),
                "mcpServers": self._mcp_servers(),
                "_meta": {"antigravity": {"systemPrompt": {"append": prompt}}},
            }
            if spec.get("resume"):
                rebuilt["sessionId"] = spec["session_id"]
            event["params"] = rebuilt
        elif method == "session/set_config_option":
            if not self.session_id or params.get("sessionId") != self.session_id or set(params) != {"sessionId", "configId", "value"}:
                raise ValueError("Invalid Antigravity config option request")
            config_id, value = params["configId"], params["value"]
            if config_id == "mode":
                if value not in ACP_MODE_VALUES:
                    raise ValueError(f"Unsupported Antigravity mode: {value!r}")
            elif config_id == "model":
                if value != self._expected_model():
                    raise ValueError(f"Unexpected Antigravity model: {value!r}")
            elif config_id == "thought_level":
                if self.spec.get("orchestrator_model") or not self.spec.get("effort") or value != self.spec.get("effort"):
                    raise ValueError(f"Unexpected Antigravity effort: {value!r}")
            else:
                raise ValueError(f"Unsupported Antigravity config option: {config_id!r}")
        elif method == "session/prompt":
            if not self.session_id or params.get("sessionId") != self.session_id or set(params) != {"sessionId", "prompt"}:
                raise ValueError("Invalid Antigravity prompt request")
            blocks = params["prompt"]
            if not isinstance(blocks, list) or not blocks:
                raise ValueError("Antigravity prompt must be a non-empty list")
            for item in blocks:
                if not isinstance(item, dict):
                    raise ValueError("Invalid Antigravity prompt item")
                kind = item.get("type")
                if kind == "text" and set(item) == {"type", "text"} and isinstance(item["text"], str):
                    continue
                if (kind == "image" and set(item) == {"type", "data", "mimeType"}
                        and isinstance(item["data"], str) and item["mimeType"] in IMAGE_MIMES):
                    continue
                raise ValueError("Unsupported Antigravity prompt item")
        elif method == "session/cancel":
            if not self.session_id or params.get("sessionId") != self.session_id or set(params) != {"sessionId"}:
                raise ValueError("Invalid Antigravity cancel request")
        else:
            raise ValueError(f"Unsupported Antigravity request: {method!r}")
        return json.dumps(event) + "\n"
