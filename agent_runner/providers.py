"""Agent CLIs a chat can run on: Claude Code, Codex, Antigravity.

The runner (runner.py) owns what is the same for every chat -- the transcript,
status, Stop, SSE, the process lifecycle. Everything that differs per CLI lives
in one `Provider` class here, and that *is* the interface:

- `launch`  -- the argv/env for one turn (one process per turn, resumed by the
  CLI's own session id);
- `begin`   -- how the message reaches the process (stdin protocol, stdin
  text, or already on argv);
- `on_event` -- one line of the CLI's output -> the runner's normalized
  transcript events (text / tool_use / tool_result / result / error);
- the lists the page shows: models and permission modes.

A provider never knows about chat kinds. The profile (runner.py) says *what*
the chat needs in neutral terms (`TurnSpec`: the system prompt, "only the
orchestrator's MCP, nothing else", the night-mode limits); each provider
translates that into its own flags. Interactive providers route questions
and tool approvals through the runner; their permission modes still decide
which requests need a person's decision.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

DATA_DIR = Path(os.environ.get("RUNNER_DATA_DIR", Path.home() / ".local/share/comfy-agent-runner"))
RUNNER_PORT = int(os.environ.get("RUNNER_PORT", 8765))
TOKENS = {t.strip() for t in os.environ.get("RUNNER_TOKENS", "").split(",") if t.strip()}
HOOKS_CONFIG = Path.home() / ".gemini/config/hooks.json"
BRIDGE_SCRIPT = Path(__file__).resolve().parent / "comfy_hook_bridge.py"

# A tool result or tool input can be megabytes (a recipe read, a workflow
# JSON). The transcript is for a person to skim, so it keeps a prefix.
MAX_SNIPPET = 4000

IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


def inline_image(path: Path) -> tuple[str, str]:
    media_type = next(t for t, ext in IMAGE_TYPES.items() if ext == path.suffix[1:])
    return media_type, base64.b64encode(path.read_bytes()).decode()


def snippet(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= MAX_SNIPPET else text[:MAX_SNIPPET] + f"\n… ({len(text) - MAX_SNIPPET} more chars)"


def send_line(proc: asyncio.subprocess.Process, obj: dict) -> None:
    proc.stdin.write((json.dumps(obj) + "\n").encode())


def tool_result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict) and c.get("type") == "text":
                parts.append(c.get("text", ""))
            elif isinstance(c, dict):
                parts.append(f"[{c.get('type')}]")
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def find_binary(env_var: str, name: str) -> str | None:
    """The CLI's path, or None if it isn't installed. The runner is a systemd
    user service, whose PATH doesn't include ~/.local/bin."""
    explicit = os.environ.get(env_var)
    if explicit:
        return explicit
    return shutil.which(name) or (str(p) if (p := Path.home() / ".local/bin" / name).exists() else None)


class LimitsStore:
    """The last usage-limit reading per provider, kept on disk so the page has
    something to show right after a runner restart. A reading arrives for free
    with every turn (Claude reports it in its stream); `probe_limits` asks for
    one on demand. Shape, the same for every provider:
    {"status": str|None, "updated_at": ts,
     "windows": [{"id": "five_hour", "utilization": 0..1|None, "resets_at": ts|None}]}"""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data: dict[str, dict] = json.loads(path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def update(self, provider_id: str, status: str | None, windows: list[dict], *, resets_at: int | float | None = None) -> None:
        entry: dict = {"status": status, "updated_at": time.time(), "windows": windows}
        if resets_at is not None:
            entry["resets_at"] = resets_at
        self.data[provider_id] = entry
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data))
        tmp.replace(self.path)


limits = LimitsStore(DATA_DIR / "limits.json")


class TokenExpired(RuntimeError):
    """A CLI's stored login token is past its expiry."""


class SetupError(Exception):
    """The CLI needs a one-time setting only the person should make; the
    message says which. Shown in the transcript as is."""


@dataclass
class TurnSpec:
    """What a chat needs from its CLI, in terms no CLI owns."""

    system_prompt: str
    # A project chat: the orchestrator's own MCP server and nothing else -- no
    # shell, no files, none of the user's own settings.
    isolated: bool = False
    mcp_url: str | None = None
    mcp_token: str | None = None
    # Night mode limits (Claude only; a night report never picks a provider).
    budget_usd: str | None = None
    disallowed: list[str] = field(default_factory=list)
    # A remote CLI cannot read this machine's files or use its account.
    remote: bool = False


@dataclass
class Launch:
    args: list[str]
    env: dict[str, str] = field(default_factory=dict)


# The runner schedules a permission check or structured user question here.
AskPermission = Callable[[str, dict], None]


class Provider:
    id: str
    label: str
    binary_env: str
    binary_name: str
    # [{"id", "label"}], the first is the default.
    models: list[dict]
    # Dev chats' permission modes (id -> picked per chat), the first is the default.
    permission_modes: list[str] = []
    # Can the CLI stop and ask the page before a tool call (Allow / Deny)?
    interactive = False
    accepts_images = False
    # A project chat needs the isolation above, which not every CLI can give.
    supports_project = False
    # Reasoning effort levels the CLI takes (empty = no such knob), and whether
    # it has a faster-output mode. Both are per-chat picks, remembered in meta.
    efforts: list[str] = []
    supports_fast = False
    supports_compact = False
    # Self-update (cli_updates.py): the CLI's own update subcommand, and the
    # same place the CLI itself asks for its newest release.
    update_args: list[str] = ["update"]
    latest_version_url: str | None = None

    # Sign-in from the page (cli_login.py): the headless login command, and
    # whether the person pastes a code back (False = the CLI shows one).
    login_args: list[str] = []
    login_status_args: list[str] = []
    login_takes_code = True

    def login_env(self, staging: Path) -> dict[str, str]:
        return {}

    def login_credential(self, staging: Path) -> tuple[Path, Path] | None:
        """(where a staged login writes its token, where the CLI reads it), or
        None for a CLI that only replaces its token on success by itself."""
        return None

    async def _command(self, *args: str) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            self.binary, *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 30)
        except asyncio.TimeoutError:
            proc.kill()
            raise
        return proc.returncode, out.decode(errors="replace")

    async def login_status(self) -> dict:
        """{"logged_in": bool, "expires_at"?: ISO time}"""
        code, _ = await self._command(*self.login_status_args)
        return {"logged_in": code == 0}

    def update_env(self) -> dict[str, str] | None:
        return None

    def parse_latest_version(self, body: str) -> str | None:
        """The newest version out of latest_version_url's response."""
        return json.loads(body).get("version")

    def context_window(self, model: str) -> int:
        return 200_000

    def get_context_window(self, chat) -> int:
        if chat.meta.get("context_model") == self.model_for(chat.meta) and chat.meta.get("context_window"):
            return chat.meta["context_window"]
        return self.context_window(self.model_for(chat.meta))

    def get_context_tokens(self, chat) -> int | None:
        return None

    def get_context_window(self, chat) -> int:
        return self.context_window(self.model_for(chat.meta))

    @property
    def binary(self) -> str | None:
        return find_binary(self.binary_env, self.binary_name)

    @property
    def available(self) -> bool:
        return self.binary is not None

    @property
    def default_model(self) -> str:
        return self.models[0]["id"]

    @property
    def model_ids(self) -> set[str]:
        return {m["id"] for m in self.models}

    def model_for(self, meta: dict) -> str:
        requested = meta.get("requested_model")
        return requested if requested in self.model_ids else self.default_model

    def mode_for(self, meta: dict) -> str | None:
        if not self.permission_modes:
            return None
        mode = meta.get("permission_mode")
        return mode if mode in self.permission_modes else self.permission_modes[0]

    def efforts_for(self, model: str) -> list[str]:
        info = next((m for m in self.models if m["id"] == model), {})
        return info.get("efforts", self.efforts)

    def effort_for(self, meta: dict) -> str | None:
        effort = meta.get("effort")
        return effort if effort in self.efforts_for(self.model_for(meta)) else None

    def fast_allowed(self, model: str) -> bool:
        """Does this model have the faster-output mode at all?"""
        return False

    def fast_for(self, meta: dict) -> bool:
        return bool(self.supports_fast and meta.get("fast_mode") and self.fast_allowed(self.model_for(meta)))

    def orchestrator_model(self, model: str) -> str | None:
        """The Orchestrator variant id for this planner model, if any."""
        info = next((m for m in self.models if m["id"] == model), {})
        return info.get("orchestrator")

    def orchestrator_for(self, meta: dict) -> bool:
        return bool(meta.get("orchestrator_mode") and self.orchestrator_model(self.model_for(meta)))

    async def recover_outputs(self, chat) -> None:
        """Recover provider-generated attachments after a runner restart."""

    MAX_GENERATED_IMAGE_BYTES = 30 * 1024 * 1024

    @classmethod
    def _save_generated_image(cls, chat, data: bytes) -> str:
        if not data or len(data) > cls.MAX_GENERATED_IMAGE_BYTES:
            raise ValueError("Generated image is empty or exceeds 30 MB")
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = "png"
        elif data.startswith(b"\xff\xd8\xff"):
            extension = "jpg"
        elif data.startswith((b"GIF87a", b"GIF89a")):
            extension = "gif"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            extension = "webp"
        else:
            raise ValueError("Unsupported generated image format")
        name = f"{hashlib.sha256(data).hexdigest()[:32]}.{extension}"
        attachments_dir = getattr(chat, "attachments_dir", None) or (chat.dir / "attachments")
        attachments_dir.mkdir(parents=True, exist_ok=True)
        path = attachments_dir / name
        if not path.exists():
            path.write_bytes(data)
        return name

    async def _publish_generated_image(self, chat, data: bytes) -> None:
        name = await asyncio.to_thread(self._save_generated_image, chat, data)
        published = chat.meta.setdefault("generated_images", [])
        if name not in published:
            await chat.emit({"type": "image", "images": [name]})
            published.append(name)
            if hasattr(chat, "save_meta"):
                chat.save_meta()

    async def probe_limits(self) -> None:
        """Take a usage-limit reading now (into `limits`); CLIs that can't
        report one leave it be."""

    # -- model catalog ---------------------------------------------------------

    MODELS_TTL = 60

    async def fetch_models(self) -> list[dict] | None:
        """The installed CLI's own model list, read without a model turn;
        None = this CLI has no catalog and `models` stays as declared."""
        return None

    async def refresh_models(self) -> None:
        """Re-read the catalog at most once a minute (failed attempts count
        too). A failed/empty read keeps the previous list -- initially the
        bundled one -- so a broken CLI never empties the picker."""
        if not hasattr(self, "_models_lock"):
            self._models_lock = asyncio.Lock()
        async with self._models_lock:
            if time.monotonic() < getattr(self, "_models_refresh_after", 0):
                return
            try:
                if not self.available:
                    return
                catalog = await self.fetch_models()
                if catalog is None:
                    return
                if not catalog:
                    raise ValueError("empty model catalog")
                self.models = catalog
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, asyncio.TimeoutError) as exc:
                print(f"{self.label} model catalog unavailable; retaining previous list: {exc}", flush=True)
            finally:
                self._models_refresh_after = time.monotonic() + self.MODELS_TTL

    @property
    def handoff_models(self) -> list[dict]:
        """The models a handoff may target (the picker can offer more)."""
        return self.models

    def describe(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "available": self.available,
            "models": self.models,
            "default": self.default_model,
            "permission_modes": self.permission_modes,
            "supports_project": self.supports_project,
            "accepts_images": self.accepts_images,
            "supports_compact": self.supports_compact,
            "efforts": self.efforts,
            "supports_fast": self.supports_fast,
            "fast_models": [m["id"] for m in self.models if self.fast_allowed(m["id"])],
            "orchestrator_models": [m["id"] for m in self.models if self.orchestrator_model(m["id"])],
        }

    # -- sessions ------------------------------------------------------------

    def new_session_id(self) -> str | None:
        """Id to store at creation, or None if the CLI hands one out itself."""
        return None

    def adopt_session(self, chat, session_id: str | None) -> None:
        """Remember the id the CLI reported; from then on a turn resumes it."""
        if session_id and chat.meta.get("session_id") != session_id:
            chat.meta["session_id"] = session_id
        if session_id and not chat.meta.get("session_started"):
            chat.meta["session_started"] = True
        chat.save_meta()

    # -- one turn ------------------------------------------------------------

    def cwd(self, chat, spec: TurnSpec, default: Path) -> Path:
        """Where the process runs; the profile's pick unless the CLI needs better."""
        return default

    def launch(self, chat, spec: TurnSpec, text: str, images: list[Path]) -> Launch:
        raise NotImplementedError

    async def begin(self, chat, proc: asyncio.subprocess.Process, spec: TurnSpec, text: str, images: list[Path]) -> None:
        """Get the message to the process. Default: it is already on argv."""
        proc.stdin.close()

    async def on_event(self, chat, proc: asyncio.subprocess.Process, event: dict, ask: AskPermission) -> None:
        raise NotImplementedError

    async def answer_request(self, proc, req_id, request, answer):
        send_line(proc, {"type": "control_response", "response": {"subtype": "success", "request_id": req_id, "response": answer}})
        await proc.stdin.drain()

    async def switch_mode(self, proc: asyncio.subprocess.Process, mode: str) -> None:
        """Apply a permission mode to a turn already running, if the CLI can."""

    # How a dev chat takes the working-copy lease: "tool" = at its first
    # file-changing call, refused by a PreToolUse hook; "turn" = for the whole
    # turn, because this CLI has no hook the runner can rely on (see edit_lock).
    lease_mode = "tool"

    async def inject(self, chat, proc: asyncio.subprocess.Process, text: str, meta: dict | None = None) -> bool:
        """Hand a message to the turn that is running right now, so the agent
        reads it before its next step (between tool calls). False = this CLI
        can't, or the turn is already over; the caller queues it instead."""
        return False

    def prompt_for(self, chat, spec: TurnSpec, text: str) -> str:
        """These CLIs have no system-prompt flag, so the instructions ride in
        the conversation's first message (the session keeps them after that)."""
        media_context = (f"Current Orchestrator chat_id: {chat.id}. To show an existing asset to the person, "
                         f"use MCP show_in_chat(chat_id=\"{chat.id}\", asset_id=<asset id>).")
        if chat.meta.get("session_started"):
            return f"{text}\n\n{media_context}"
        return (
            f"{spec.system_prompt}\n{media_context}\n"
            "You cannot ask the person for permission mid-turn: if an action is refused or denied, "
            "say so plainly and stop instead of working around it."
            + ("" if spec.isolated else " Read CLAUDE.md in the repo root first.")
            + f"\n\n---\n{text}"
        )


# --- Claude Code ------------------------------------------------------------


CLAUDE_EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultracode"]


class ClaudeProvider(Provider):
    id = "claude"
    label = "Claude"
    binary_env = "CLAUDE_BIN"
    login_args = ["auth", "login", "--claudeai"]
    binary_name = "claude"

    @property
    def latest_version_url(self) -> str:
        """The native installer's own source, on the channel `claude update`
        follows (autoUpdatesChannel in settings; "latest" unless set)."""
        channel = "latest"
        try:
            channel = json.loads((Path.home() / ".claude/settings.json").read_text()).get("autoUpdatesChannel") or channel
        except (OSError, ValueError, AttributeError):
            pass
        return f"https://downloads.claude.ai/claude-code-releases/{channel}"

    def parse_latest_version(self, body: str) -> str | None:
        return body.strip() or None
    # The picker's list is the CLI's own catalog (`fetch_models`): the
    # family aliases (opus/sonnet/fable/haiku, which the CLI resolves to the
    # newest model of that family, so a chat on an alias follows upgrades)
    # plus every pinned older id. This is only the fallback until the first
    # read. "ultracode" is not a level the catalog lists but a session mode
    # the same --effort flag turns on, so every model with efforts gets it.
    models = [
        {"id": "opus", "label": "Opus", "efforts": CLAUDE_EFFORTS, "fast": True},
        {"id": "fable", "label": "Fable", "efforts": CLAUDE_EFFORTS},
        {"id": "sonnet", "label": "Sonnet", "efforts": CLAUDE_EFFORTS},
        {"id": "haiku", "label": "Haiku", "efforts": CLAUDE_EFFORTS},
    ]
    # How a dev chat's tool calls get approved (the CLI's --permission-mode).
    permission_modes = ["auto", "default", "acceptEdits"]
    interactive = True
    accepts_images = True
    supports_project = True
    # "ultracode" is not a level but a session mode the same flag turns on: the
    # model orchestrates dynamic workflows on every substantial task, optimizing
    # for the most exhaustive answer with no regard for token cost.
    efforts = CLAUDE_EFFORTS
    # Fast mode: the same Opus, answering faster, at a higher price per token
    # (a research preview of the CLI; `/fast` in a terminal). Only Opus has it.
    supports_fast = True
    # `/compact` is a CLI command and works headless, as a plain message.
    supports_compact = True

    def fast_allowed(self, model):
        return bool(next((m for m in self.models if m["id"] == model), {}).get("fast"))

    @property
    def handoff_models(self):
        # Handoff rules are keyed by target; aliases keep them stable across
        # model upgrades, and a pinned old model is never worth handing to.
        return [m for m in self.models if not m["id"].startswith("claude-")]

    async def fetch_models(self):
        """`initialize` answers with the CLI's model catalog before any turn:
        no tokens spent, no session written, none of the user's settings."""
        proc = await asyncio.create_subprocess_exec(
            self.binary, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--setting-sources", "", "--tools", "", "--no-session-persistence",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            send_line(proc, {"type": "control_request", "request_id": "catalog", "request": {"subtype": "initialize", "hooks": None}})
            await proc.stdin.drain()
            async with asyncio.timeout(20):
                async for line in proc.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    response = event.get("response") or {}
                    if event.get("type") == "control_response" and response.get("request_id") == "catalog":
                        if response.get("subtype") == "error":
                            raise RuntimeError(response.get("error") or "initialize failed")
                        return self.catalog_from(response["response"]["models"])
            raise RuntimeError("Claude CLI returned no model catalog")
        finally:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    @staticmethod
    def catalog_from(entries: list[dict]) -> list[dict]:
        """Aliases plus pinned ids, minus a pinned id an alias already
        resolves to (the alias wins: it follows upgrades), the CLI's own
        default first. "default" itself is dropped -- it is one of the rest."""
        default = next((e["resolvedModel"] for e in entries if e["value"] == "default"), None)
        aliased = {e.get("resolvedModel") for e in entries if e["value"] != "default" and not e["value"].startswith("claude-")}
        catalog = []
        for e in entries:
            value = e["value"]
            if value == "default" or (value.startswith("claude-") and value in aliased):
                continue
            efforts = list(e.get("supportedEffortLevels") or []) if e.get("supportsEffort") else []
            if efforts:
                efforts.append("ultracode")
            catalog.append({
                "id": value, "label": e.get("displayName") or value,
                "resolved": e.get("resolvedModel") or value,
                "efforts": efforts, "fast": bool(e.get("supportsFastMode")),
            })
        catalog.sort(key=lambda m: m["resolved"] != default)
        return catalog

    def get_context_window(self, chat):
        # The CLI reports each model's real window with every turn's result
        # (1M for all three families today, not the 200k older ones had);
        # until the first turn there is only the base default.
        if chat.meta.get("context_model") == self.model_for(chat.meta) and chat.meta.get("context_window"):
            return chat.meta["context_window"]
        return super().get_context_window(chat)

    def model_for(self, meta):
        # A catalog change must never silently switch an existing chat's
        # model; an exact id from before the aliases is a valid --model too.
        return meta.get("requested_model") or self.default_model

    def mode_for(self, meta):
        # A night report is always auto -- there is nobody to ask.
        if meta.get("origin") == "agent":
            return "auto"
        return super().mode_for(meta)

    def new_session_id(self):
        import uuid

        return str(uuid.uuid4())

    def session_args(self, meta: dict) -> list[str]:
        if meta.get("session_started"):
            return ["--resume", meta["session_id"]]
        return ["--session-id", meta["session_id"]]

    def launch(self, chat, spec, text, images):
        args = [
            self.binary, "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json", "--verbose",
            # Resuming with a different --model is fine: the session is the
            # transcript, not the model, so switching mid-chat takes effect on
            # the next turn.
            "--model", self.model_for(chat.meta),
        ]
        if chat.meta.get("origin") != "agent":
            # Built-in follow-up hint after each turn (stream-json emits
            # `prompt_suggestion`). Skipped for unattended night-mode turns.
            args.append("--prompt-suggestions")
        if spec.isolated:
            mcp_path = chat.dir / "mcp.json"
            mcp_path.write_text(json.dumps({
                "mcpServers": {
                    "orchestrator": {
                        "type": "http",
                        "url": spec.mcp_url,
                        "headers": {"Authorization": f"Bearer {spec.mcp_token}"},
                    }
                }
            }))
            mcp_path.chmod(0o600)
            args += [
                # Exactly one built-in tool (AskUserQuestion) plus the MCP
                # server below -- no Bash/Read/Edit/WebFetch/etc, and none of
                # the user's own settings/CLAUDE.md/plugins leak into a project
                # chat. AskUserQuestion always rides can_use_tool regardless of
                # --allowedTools (that's how its answer gets delivered back, see
                # ask_permission's is_question branch), hence
                # --permission-prompt-tool stdio here; every other tool call
                # this chat can make is already pre-allowed, so nothing else
                # reaches that channel or gets parked on the page.
                "--tools", "AskUserQuestion",
                "--setting-sources", "",
                "--strict-mcp-config", "--mcp-config", str(mcp_path),
                "--allowedTools", "mcp__orchestrator", "AskUserQuestion",
                "--permission-prompt-tool", "stdio",
            ]
        else:
            # The user's own settings, CLAUDE.md, memory and MCP servers load
            # as they would in a terminal (no --setting-sources override). The
            # permission mode is the chat's own pick; whatever it wants
            # confirmed comes to the page -- or, in a turn started by a bug
            # report, is denied (Profile.auto_decide).
            args += ["--permission-mode", self.mode_for(chat.meta), "--permission-prompt-tool", "stdio"]
            if spec.budget_usd:
                args += ["--max-budget-usd", spec.budget_usd]
            if spec.disallowed:
                args += ["--disallowedTools", *spec.disallowed]
        if effort := self.effort_for(chat.meta):
            args += ["--effort", effort]
        settings: dict = {}
        env: dict[str, str] = {}
        if self.fast_for(chat.meta):
            settings["fastMode"] = True
        if not spec.isolated:
            # Gmail, Home Assistant and the like: no use here, and their tool
            # lists (250 names) came along with nearly every message.
            settings["disableClaudeAiConnectors"] = True
            # A dev chat shares the working copy with other dev chats: a
            # PreToolUse hook asks the runner before any call that would change
            # files (edit_lock). Hooks run even where permissions auto-allow.
            settings["hooks"] = {"PreToolUse": [{
                "matcher": "Edit|Write|MultiEdit|NotebookEdit|Bash",
                "hooks": [{"type": "command", "command": f"python3 {BRIDGE_SCRIPT}", "timeout": 30}],
            }]}
            env = {"COMFY_AGENT_RUNNER_IPC": f"http://127.0.0.1:{RUNNER_PORT}/hooks/pre-tool",
                   "COMFY_CHAT_ID": chat.id}
        if settings:
            # --settings layers on top of every setting source, including a
            # project chat's empty one.
            args += ["--settings", json.dumps(settings)]
        args += ["--append-system-prompt", spec.system_prompt, *self.session_args(chat.meta)]
        return Launch(args, env=env)

    async def begin(self, chat, proc, spec, text, images):
        chat.turn_state["remote"] = spec.remote
        send_line(proc, {"type": "control_request", "request_id": "init", "request": {"subtype": "initialize", "hooks": None}})
        content: str | list = text
        if images:
            # Straight into the message as image blocks, the same as a paste
            # into a terminal session -- no tool call needed to see them.
            content = [self._image_block(p) for p in images]
            if text:
                content.append({"type": "text", "text": text})
        send_line(proc, {"type": "user", "message": {"role": "user", "content": content}})
        await proc.stdin.drain()

    @staticmethod
    def _image_block(path: Path) -> dict:
        media_type, data = inline_image(path)
        return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}

    async def on_event(self, chat, proc, e, ask):
        t = e.get("type")
        if t == "control_request":
            req_id, request = e.get("request_id"), e.get("request") or {}
            if request.get("subtype") == "can_use_tool":
                ask(req_id, request)
            else:
                send_line(proc, {"type": "control_response", "response": {"subtype": "error", "request_id": req_id, "error": "not supported by the agent runner"}})
                await proc.stdin.drain()
        elif t == "system" and e.get("subtype") == "init":
            if not chat.meta.get("session_started"):
                chat.meta["session_started"] = True
                chat.save_meta()
            chat.meta["model"] = e.get("model")
            # claude.ai's own connectors are not ours to warn about.
            failed = [
                s.get("name") for s in e.get("mcp_servers", [])
                if s.get("status") != "connected" and not str(s.get("name", "")).startswith("claude.ai ")
            ]
            if failed:
                await chat.emit({"type": "error", "text": f"MCP server not connected: {', '.join(failed)}"})
        elif t == "assistant":
            self.record_context(chat, e)
            is_api_err = bool(e.get("isApiErrorMessage") or e.get("error"))
            for c in e.get("message", {}).get("content", []):
                if c.get("type") == "text" and c.get("text", "").strip():
                    if is_api_err:
                        chat.turn_state["last_error_text"] = c["text"]
                        await chat.emit({"type": "error", "text": c["text"]})
                    else:
                        await chat.emit({"type": "text", "text": c["text"]})
                elif c.get("type") == "tool_use":
                    await chat.emit({"type": "tool_use", "id": c.get("id"), "name": c.get("name"), "input": snippet(c.get("input"))})
        elif t == "user":
            content = e.get("message", {}).get("content", [])
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "tool_result":
                        await chat.emit({
                            "type": "tool_result",
                            "tool_use_id": c.get("tool_use_id"),
                            "is_error": bool(c.get("is_error")),
                            "content": snippet(tool_result_text(c.get("content"))),
                        })
        elif t == "system" and e.get("subtype") == "compact_boundary":
            meta = e.get("compact_metadata") or {}
            if isinstance(meta.get("post_tokens"), int):
                chat.meta["context_tokens"] = meta["post_tokens"]
                chat.save_meta()
            await chat.emit({"type": "text", "text": f"Context compacted: {meta.get('pre_tokens', '?')} → {meta.get('post_tokens', '?')} tokens."})
        elif t == "rate_limit_event" and not chat.turn_state.get("remote"):
            self.record_limits(e.get("rate_limit_info") or {})
        elif t == "prompt_suggestion":
            suggestion = e.get("suggestion")
            if isinstance(suggestion, str) and suggestion.strip():
                await chat.emit({"type": "prompt_suggestion", "text": suggestion.strip()})
            close_task = chat.turn_state.pop("_suggestion_close_task", None)
            if close_task:
                close_task.cancel()
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
        elif t == "result":
            self.record_window(chat, e.get("modelUsage") or {})
            is_err = bool(e.get("is_error"))
            if is_err:
                if not chat.turn_state.get("last_error_text"):
                    errs = e.get("errors")
                    err_txt = (
                        "\n".join(str(x) for x in errs if x)
                        if isinstance(errs, list) and errs
                        else (e.get("result") if isinstance(e.get("result"), str) and e.get("result").strip() else None)
                    )
                    if err_txt:
                        chat.turn_state["last_error_text"] = err_txt
                        await chat.emit({"type": "error", "text": err_txt})
                if chat.turn_state.get("last_error_text"):
                    chat.turn_state["failed"] = True
            await chat.emit({
                "type": "result",
                "is_error": is_err,
                "subtype": e.get("subtype"),
                "duration_ms": e.get("duration_ms"),
                "cost_usd": e.get("total_cost_usd"),
                "num_turns": e.get("num_turns"),
                "context_tokens": chat.meta.get("context_tokens"),
                "context_window": self.get_context_window(chat),
            })
            # Give Claude a brief window to emit `prompt_suggestion` after
            # `result` before closing stdin (which exits the CLI).
            if (not is_err and not chat.turn_state.get("remote") and chat.meta.get("origin") != "agent"
                    and proc.stdin and not proc.stdin.is_closing()):
                async def _close_later():
                    try:
                        await asyncio.sleep(2.5)
                        if proc.stdin and not proc.stdin.is_closing():
                            proc.stdin.close()
                    except asyncio.CancelledError:
                        pass
                chat.turn_state["_suggestion_close_task"] = asyncio.create_task(_close_later())
            elif proc.stdin:
                proc.stdin.close()

    @staticmethod
    def record_context(chat, event: dict) -> None:
        """What the model just read is the context in use: the last call's
        input, cached or not. A subagent's own calls don't count -- they have
        their own context."""
        if event.get("parent_tool_use_id"):
            return
        usage = (event.get("message") or {}).get("usage") or {}
        tokens = sum(usage.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        if tokens > 0:
            chat.meta["context_tokens"] = tokens
            chat.save_meta()

    def record_window(self, chat, model_usage: dict) -> None:
        """The result's modelUsage names every model that ran (a subagent may
        be a different one); the window that matters is the main model's."""
        main = chat.meta.get("model")
        entry = model_usage.get(main) or next(iter(model_usage.values()), None) or {}
        window = entry.get("contextWindow")
        if isinstance(window, int) and window > 0:
            chat.meta["context_window"] = window
            chat.meta["context_model"] = self.model_for(chat.meta)
            chat.save_meta()

    def record_limits(self, info: dict) -> None:
        """rate_limit_info: `unifiedWindows` holds each window the plan has
        (five_hour, seven_day...) with its utilization 0..1 and reset time;
        older shapes only name the window that's closest to its limit."""
        windows = [
            {"id": name, "utilization": w.get("utilization"), "resets_at": w.get("resetsAt"),
             **({"status": w["status"]} if w.get("status") else {})}
            for name, w in (info.get("unifiedWindows") or {}).items()
        ]
        if not windows and info.get("rateLimitType"):
            windows = [{"id": info["rateLimitType"], "utilization": None, "resets_at": info.get("resetsAt")}]
        if windows:
            # A turn's event knows the plan windows only; keep the credit
            # reading the usage endpoint added.
            kept = [w for w in (limits.data.get(self.id) or {}).get("windows", []) if w["id"] not in {n["id"] for n in windows}]
            limits.update(self.id, info.get("status"), windows + kept, resets_at=info.get("resetsAt"))

    CREDENTIALS = Path.home() / ".claude" / ".credentials.json"
    USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

    def _read_usage(self) -> dict:
        """Blocking. The same endpoint the CLI's own `/usage` and the desktop
        app read: plan usage without a model turn, so it costs nothing. It
        authenticates with the CLI's own OAuth login. The token is only read here; an expired one is renewed by the CLI
        itself (renew_login), never by rotating the refresh token behind
        its back, which could log it out."""
        import urllib.error
        import urllib.request

        try:
            oauth = json.loads(self.CREDENTIALS.read_text()).get("claudeAiOauth") or {}
        except (OSError, ValueError):
            oauth = {}
        if not oauth.get("accessToken"):
            raise RuntimeError("No Claude login found (~/.claude/.credentials.json)")
        if (oauth.get("expiresAt") or 0) / 1000 < time.time():
            raise TokenExpired("The Claude login token has expired")
        request = urllib.request.Request(self.USAGE_URL, headers={
            "Authorization": f"Bearer {oauth['accessToken']}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "comfy-agent-runner",
        })
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Couldn't read the Claude usage: {exc}") from exc

    @staticmethod
    def _iso_epoch(value) -> int | None:
        try:
            return int(datetime.fromisoformat(value).timestamp())
        except (TypeError, ValueError):
            return None

    def usage_windows(self, usage: dict) -> list[dict]:
        """Windows from the usage payload. `utilization` there is a percent
        (14.0), not 0..1. Besides session/weekly there is the promotional
        cloud-session credit (a dollar allowance); its key is an internal
        codename that changes, so it is recognised by shape: any other block
        with a dollar limit."""
        windows = []
        for key, label in (("five_hour", None), ("seven_day", None)):
            block = usage.get(key)
            if isinstance(block, dict) and block.get("utilization") is not None:
                windows.append({"id": key, "utilization": block["utilization"] / 100, "resets_at": self._iso_epoch(block.get("resets_at"))})
        for key, block in usage.items():
            if key in ("five_hour", "seven_day", "extra_usage") or not isinstance(block, dict) or block.get("limit_dollars") is None:
                continue
            limit, used = block["limit_dollars"], block.get("used_dollars") or 0
            windows.append({
                "id": "cloud_credits",
                "label": f"Cloud credits: ${used:g} of ${limit:g} used",
                "utilization": block.get("utilization", used / limit if limit else None) / 100 if block.get("utilization") is not None else None,
                "resets_at": self._iso_epoch(block.get("resets_at")),
            })
            break
        return windows

    async def login_status(self) -> dict:
        _, out = await self._command("auth", "status", "--json")
        data = json.loads(out)
        return {"logged_in": bool(data.get("loggedIn")), "expires_at": data.get("loginExpiresAt")}

    async def renew_login(self) -> None:
        """Let the CLI renew its own expired login: `claude auth status`
        refreshes the OAuth token as a side effect (verified on 2.1.304), with
        no model call. The CLI does the rotation itself, so nothing here ever
        touches the refresh token."""
        proc = await asyncio.create_subprocess_exec(
            self.binary, "auth", "status",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), 60)
        except asyncio.TimeoutError:
            proc.kill()
            raise

    async def probe_limits(self):
        try:
            usage = await asyncio.to_thread(self._read_usage)
        except TokenExpired:
            # An idle night lets the ~8 h token lapse; renew it and retry once.
            await self.renew_login()
            usage = await asyncio.to_thread(self._read_usage)
        if windows := self.usage_windows(usage):
            limits.update(self.id, None, windows)

    async def switch_mode(self, proc, mode):
        import uuid

        send_line(proc, {"type": "control_request", "request_id": f"mode-{uuid.uuid4().hex[:8]}", "request": {"subtype": "set_permission_mode", "mode": mode}})
        await proc.stdin.drain()

    async def inject(self, chat, proc, text, meta=None):
        """stream-json stdin is read all turn long: a user line written while
        tools run is queued by the CLI and read after the current tool result
        (verified 2026-11-27 against a live `claude -p`: `sleep 12` running,
        line sent at 4 s, the final reply of the SAME turn used it)."""
        if chat.turn_state.get("result_received") or proc.stdin.is_closing():
            return False
        try:
            send_line(proc, {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}})
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            return False
        return True


# --- Codex ------------------------------------------------------------------


class CodexProvider(Provider):
    """One stdio JSON-RPC app-server per turn, with persistent thread resume.
    Questions and tool approvals use the runner's existing interaction cards.
    """

    id = "codex"
    label = "Codex"
    binary_env = "CODEX_BIN"
    binary_name = "codex"
    # What the CLI itself checks (cached in ~/.codex/version.json); tags are "rust-v0.170.0".
    login_args = ["login", "--device-auth"]
    login_status_args = ["login", "status"]
    login_takes_code = False

    def login_env(self, staging):
        return {"CODEX_HOME": str(staging)}

    def login_credential(self, staging):
        home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        return staging / "auth.json", home / "auth.json"

    latest_version_url = "https://api.github.com/repos/openai/codex/releases/latest"

    def update_env(self) -> dict[str, str] | None:
        if not self.binary:
            return None
        executable = Path(self.binary).resolve()
        npm_layout = ("lib", "node_modules", "@openai", "codex", "bin", "codex.js")
        if executable.parts[-len(npm_layout):] != npm_layout:
            return None
        # Codex invokes npm for this installation. Keep npm pointed at the
        # prefix that owns the running CLI, even if its default is /usr/local.
        prefix = executable.parents[len(npm_layout) - 1]
        return {**os.environ, "npm_config_prefix": str(prefix)}

    def parse_latest_version(self, body: str) -> str | None:
        return (json.loads(body).get("tag_name") or "").removeprefix("rust-v") or None
    models = [
        {"id": "gpt-6.1-sol", "label": "GPT-6.1 Sol", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]},
        {"id": "gpt-6-astra", "label": "GPT-6 Astra", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]},
        {"id": "gpt-6-luna", "label": "GPT-6 Luna", "efforts": ["low", "medium", "high", "xhigh", "max"]},
    ]
    permission_modes = ["ask", "auto", "full"]
    interactive = True
    accepts_images = True
    # A project chat: read-only sandbox, the user's own config (other MCP
    # servers, plugins) not loaded, the orchestrator's MCP the only tool that
    # reaches anything. The shell is still there, but it can only read.
    supports_project = True
    MCP_TOKEN_ENV = "ORCH_MCP_TOKEN"
    # Union for backwards-compatible clients; each model has its exact list.
    efforts = ["low", "medium", "high", "xhigh", "max", "ultra"]
    supports_fast = True
    supports_compact = True
    # Effective defaults from the 0.163.0 catalog (95% of the raw window).
    # A thread's live modelContextWindow overrides these, including config.
    CONTEXT_WINDOWS = {"gpt-6.1-sol": 475_000, "gpt-6-astra": 258_400, "gpt-6-luna": 258_400}

    SANDBOX = {"ask": "workspace-write", "auto": "workspace-write",
               "full": "danger-full-access", "readOnly": "read-only"}
    APPROVAL_METHODS = {
        "item/commandExecution/requestApproval": "Bash",
        "item/fileChange/requestApproval": "Edit",
        "item/permissions/requestApproval": "Permissions",
    }

    def mode_for(self, meta):
        # Retired fixed Dev modes migrate to Ask, so additional rights still
        # require a person's decision. Project isolation is enforced in begin.
        mode = meta.get("permission_mode")
        return mode if mode in self.permission_modes else "ask"

    async def recover_outputs(self, chat):
        # Import only this thread's saved generated images; never arbitrary
        # model-supplied paths. This also recovers pre-integration generations.
        from uuid import UUID

        try:
            session_id = str(UUID(chat.meta.get("session_id")))
        except (ValueError, TypeError, AttributeError):
            return
        home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        for root in (home, chat.dir / "codex-home"):
            for path in sorted((root / "generated_images" / session_id).glob("*")):
                if path.is_symlink() or not path.is_file() or path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                    continue
                if path.stat().st_size > self.MAX_GENERATED_IMAGE_BYTES:
                    continue
                await self._publish_generated_image(chat, await asyncio.to_thread(path.read_bytes))

    def context_window(self, model: str) -> int:
        # The catalog can name a model this table doesn't know (the default
        # itself, after a CLI update): until its first turn reports the live
        # window, assume the smallest known one rather than crash /chats.
        return self.CONTEXT_WINDOWS.get(model, min(self.CONTEXT_WINDOWS.values()))

    def get_context_window(self, chat) -> int:
        if chat.meta.get("context_model") == self.model_for(chat.meta):
            if window := chat.meta.get("context_window"):
                return window
        return super().get_context_window(chat)

    @staticmethod
    def _record_context(chat, last: dict, window, model: str) -> int | None:
        if not isinstance(last, dict):
            return None
        tokens = last.get("totalTokens", last.get("total_tokens"))
        if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens < 0:
            return None
        chat.meta["context_tokens"] = tokens
        if chat.meta.get("context_model") != model:
            chat.meta.pop("context_window", None)
        chat.meta["context_model"] = model
        if isinstance(window, int) and not isinstance(window, bool) and window > 0:
            chat.meta["context_window"] = window
        return tokens

    def get_context_window(self, chat) -> int:
        if chat.meta.get("context_model") == self.model_for(chat.meta) and chat.meta.get("context_window"):
            return chat.meta["context_window"]
        return self.context_window(self.model_for(chat.meta))

    def get_context_tokens(self, chat) -> int | None:
        # Backfill pre-upgrade chats from only their own recent rollout tail.
        from uuid import UUID

        try:
            session_id = str(UUID(chat.meta.get("session_id")))
        except (ValueError, TypeError, AttributeError):
            return None
        home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        for path in (home / "sessions").glob(f"**/*-{session_id}.jsonl"):
            try:
                with path.open("rb") as stream:
                    stream.seek(max(0, path.stat().st_size - 262144))
                    lines = stream.read().splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                payload = event.get("payload") or {}
                if not isinstance(payload, dict):
                    continue
                if event.get("type") != "event_msg" or payload.get("type") != "token_count":
                    continue
                info = payload.get("info") or {}
                tokens = self._record_context(
                    chat, info.get("last_token_usage") or {}, info.get("model_context_window"),
                    chat.meta.get("model") or self.model_for(chat.meta),
                )
                if tokens is not None:
                    return tokens
        return None

    def fast_allowed(self, model):
        return model in self.model_ids

    def launch(self, chat, spec, text, images):
        args = [self.binary, "app-server", "--stdio",
                "-c", 'features.default_mode_request_user_input=true']
        env = {}
        if spec.isolated:
            # app-server has no --ignore-user-config. A separate home loads
            # no personal config/plugins, but shares login and existing threads.
            home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
            isolated_home = chat.dir / "codex-home"
            isolated_home.mkdir(exist_ok=True)
            for name in ("auth.json", "sessions", "models_cache.json"):
                target = isolated_home / name
                if not target.exists() and not target.is_symlink() and (home / name).exists():
                    target.symlink_to(home / name)
            env["CODEX_HOME"] = str(isolated_home)
            env[self.MCP_TOKEN_ENV] = spec.mcp_token
            args += ["-c", "features.plugins=false", "-c", "features.apps=false",
                     "-c", "features.image_generation=true",
                     "-c", f"mcp_servers.orchestrator.url={json.dumps(spec.mcp_url)}",
                     "-c", f'mcp_servers.orchestrator.bearer_token_env_var="{self.MCP_TOKEN_ENV}"',
                     "-c", 'mcp_servers.orchestrator.default_tools_approval_mode="approve"',
                     # Some orchestrator tools wait for the person's Allow /
                     # Deny (runner request_approval, up to 10 min); Codex's
                     # default 60 s would cut them off.
                     "-c", "mcp_servers.orchestrator.tool_timeout_sec=900"]
        else:
            # Dev chat: the same PreToolUse gate as Claude's (edit_lock). Codex's
            # hook payload is read as Claude's (`tool_name`/`tool_input`); NOT yet
            # verified against a live Codex (usage limit, 2026-11-27).
            # `-c` values are TOML, not JSON: an inline table needs `key=value`,
            # and anything unparseable is taken as a string, which Codex 0.172
            # rejects at startup ("hooks: expected a sequence") -- the process
            # exits at once and the chat reports "transport closed".
            command = json.dumps(f"python3 {BRIDGE_SCRIPT}")
            args += ["-c", 'hooks.PreToolUse=[{matcher="*",hooks=[{type="command",'
                           f'command={command},timeout=30}}]}}]']
            env["COMFY_AGENT_RUNNER_IPC"] = f"http://127.0.0.1:{RUNNER_PORT}/hooks/pre-tool"
            env["COMFY_CHAT_ID"] = chat.id
        return Launch(args, env)

    async def begin(self, chat, proc, spec, text, images):
        mode = "readOnly" if spec.isolated else self.mode_for(chat.meta)
        chat.turn_state["remote"] = spec.remote
        prompt = spec.system_prompt
        if spec.isolated:
            prompt = prompt.replace(
                "Your only tools are the orchestrator's MCP tools.",
                "Use the orchestrator's MCP tools for project operations. "
                "You may also use the built-in image_gen tool to generate or edit images when asked. "
                "This is an explicit exception to the MCP-only restriction; generated images "
                "are automatically attached to this chat. Use the built-in tool directly; "
                "do not use shell scripts, external APIs, or API keys for generation. "
                "If image_gen is unavailable, report that limitation.",
            )
            prompt = prompt.replace(
                "You have no shell and no file\naccess.",
                "This runtime also exposes a read-only shell; use only the orchestrator MCP for project work.",
            )
        elif not spec.remote:
            prompt += "\nRead CLAUDE.md in the repo root before doing repository work."
        instructions = prompt + (
            "\nThis Codex client supports structured user questions via request_user_input. "
            "Use it for questions that need an answer, and wait for the answer before finishing. "
            + ("Tool approval requests appear as Allow/Deny cards in the page. " if mode in ("ask", "auto")
               else "Tool permissions are fixed for this turn; disallowed actions cannot be approved. ")
            + "If a tool is denied, stop and report the denial."
        )
        params = {
            "model": self.model_for(chat.meta), "sandbox": self.SANDBOX[mode],
            "approvalPolicy": "on-request" if mode in ("ask", "auto") else "never",
            "approvalsReviewer": "auto_review" if mode == "auto" else "user",
            "serviceTier": "priority" if self.fast_for(chat.meta) else "default",
            "developerInstructions": instructions,
        }
        if effort := self.effort_for(chat.meta):
            params["config"] = {"model_reasoning_effort": effort}
        if chat.meta.get("session_started"):
            params.update(threadId=chat.meta["session_id"], excludeTurns=True)
        chat.turn_state["compact"] = text.strip() == "/compact" and not images
        chat.turn_state["context_model"] = self.model_for(chat.meta)
        chat.turn_state["tool_approvals"] = mode in ("ask", "auto")
        chat.turn_state["rpc_thread"] = params
        if spec.isolated:
            digest = hashlib.sha256(instructions.encode()).hexdigest()
            chat.turn_state["instructions_digest"] = digest
            if chat.meta.get("session_started") and chat.meta.get("codex_instructions_digest") != digest:
                # resume accepts developerInstructions but this CLI keeps the
                # original developer message. Append the current policy using
                # the native history API, preserving the existing conversation.
                chat.turn_state["instructions_update"] = instructions
        chat.turn_state["expects_result"] = True
        inputs = [{"type": "text", "text": text}]
        for path in images:
            if spec.remote:
                mime, encoded = inline_image(path)
                inputs.append({"type": "image", "url": f"data:{mime};base64,{encoded}"})
            else:
                inputs.append({"type": "localImage", "path": str(path)})
        chat.turn_state["rpc_input"] = inputs
        send_line(proc, {"id": "init", "method": "initialize", "params": {
            "clientInfo": {"name": "comfy_orchestrator", "version": "1"},
            "capabilities": {"experimentalApi": True},
        }})
        await proc.stdin.drain()

    async def on_event(self, chat, proc, e, ask):
        method, params = e.get("method"), e.get("params") or {}
        state = chat.turn_state
        if method and "id" in e:
            if method == "item/tool/requestUserInput":
                # Keep Codex ids private; the existing UI answers by question text.
                questions = params.get("questions") or []
                request = {"tool_name": "AskUserQuestion", "requires_user_interaction": True,
                           "input": {"questions": [dict(q, multiSelect=False, options=q.get("options") or []) for q in questions]},
                           "codex_id": e["id"], "codex_questions": questions}
                ask(f'{params["turnId"]}:{e["id"]}', request)
            elif (method == "mcpServer/elicitation/request" and state.get("remote") and params.get("mode") == "form"
                  and not (params.get("requestedSchema") or {}).get("properties")):
                # MCP approval in a local Codex profile. Only yes/no forms can
                # be represented by the existing card, never arbitrary fields.
                ask(f'{params.get("turnId")}:{e["id"]}', {
                    "tool_name": params.get("serverName") or "MCP", "description": params.get("message", ""),
                    "input": {}, "codex_id": e["id"], "codex_method": method, "allowed_decisions": ["allow", "deny"],
                })
            elif method in self.APPROVAL_METHODS:
                request = {
                    "tool_name": self.APPROVAL_METHODS[method], "description": params.get("reason") or "",
                    "input": params, "codex_id": e["id"], "codex_method": method,
                }
                if method == "item/fileChange/requestApproval":
                    request["input"] = dict(params, changes=state.get("file_changes", {}).get(params.get("itemId"), []))
                available = params.get("availableDecisions")
                request["allowed_decisions"] = ["deny"]
                if available is None or "accept" in available:
                    request["allowed_decisions"].insert(0, "allow")
                if not state.get("tool_approvals"):
                    # A project/read-only/legacy fixed mode must never acquire
                    # extra rights through an unexpected server request.
                    await self.answer_request(proc, str(e["id"]), request, {"behavior": "deny"})
                    await chat.emit({"type": "error", "text": "Codex requested permissions unavailable in this mode."})
                else:
                    ask(f'{params["turnId"]}:{e["id"]}', request)
            else:
                # Never silently approve an unimplemented server request.
                send_line(proc, {"id": e["id"], "error": {"code": -32601, "message": f"Unsupported client request: {method}"}})
                await proc.stdin.drain()
                await chat.emit({"type": "error", "text": f"Codex requested unsupported interaction: {method}"})
            return
        if params.get("threadId") and params["threadId"] != chat.meta.get("session_id"):
            # A child thread's completion must not close the parent server.
            return
        if method == "turn/started":
            state["turn_id"] = (params.get("turn") or {}).get("id")
            return
        if not method and str(e.get("id", "")).startswith("steer:"):
            # A refused steer (the turn ended a moment ago) must not fail the
            # turn: the text just waits in the chat's queue for the next one.
            entry = state.get("steering", {}).pop(e["id"], None)
            if isinstance(entry, tuple):
                text, steer_meta = entry
            else:
                text, steer_meta = entry, {}
            if e.get("error") and text:
                chat.meta.setdefault("queue", []).append(
                    {"id": e["id"][6:], "text": text, "images": [], "files": [], "ts": time.time(), **(steer_meta or {})})
                chat.save_meta()
            return
        if not method and "id" in e:
            state.get("async_answers_inflight", set()).discard(e["id"])
            if e.get("error"):
                state["failed"] = True
                await chat.emit({"type": "error", "text": (e["error"].get("message") or snippet(e["error"]))})
                proc.stdin.close()
                return
            result = e.get("result") or {}
            if e["id"] == "init":
                send_line(proc, {"method": "initialized"})
                send_line(proc, {"id": "thread", "method": "thread/resume" if chat.meta.get("session_started") else "thread/start",
                                 "params": state.pop("rpc_thread")})
            elif e["id"] == "thread":
                self.adopt_session(chat, result["thread"]["id"])
                chat.meta["model"] = result.get("model")
                chat.save_meta()
                if instructions := state.pop("instructions_update", None):
                    send_line(proc, {"id": "project_instructions", "method": "thread/inject_items", "params": {
                        "threadId": chat.meta["session_id"],
                        "items": [{"type": "message", "role": "developer", "content": [
                            {"type": "input_text", "text": "Updated project instructions (replace earlier project instructions):\n" + instructions}
                        ]}],
                    }})
                    await proc.stdin.drain()
                    return
            if e["id"] in ("thread", "project_instructions"):
                if digest := state.pop("instructions_digest", None):
                    chat.meta["codex_instructions_digest"] = digest
                    chat.save_meta()
                if state.get("compact"):
                    state.pop("rpc_input", None)
                    send_line(proc, {"id": "compact", "method": "thread/compact/start",
                                     "params": {"threadId": chat.meta["session_id"]}})
                else:
                    send_line(proc, {"id": "turn", "method": "turn/start", "params": {
                        "threadId": chat.meta["session_id"], "input": state.pop("rpc_input"),
                    }})
            await proc.stdin.drain()
            return
        if method == "account/rateLimits/updated" and not state.get("remote"):
            self.record_limits(params.get("rateLimits") or {})
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage") or {}
            state["usage"] = usage.get("last") or {}
            self._record_context(chat, state["usage"], usage.get("modelContextWindow"),
                                 state.get("context_model", self.model_for(chat.meta)))
            chat.save_meta()
        elif method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            kind, item_id, done = item.get("type"), item.get("id"), method == "item/completed"
            if kind == "fileChange":
                state.setdefault("file_changes", {})[item_id] = item.get("changes") or []
            if kind == "imageGeneration" or (kind == "Extension" and item.get("kind") == "image_gen.generation"):
                seen = state.setdefault("tools", set())
                if item_id not in seen:
                    seen.add(item_id)
                    await chat.emit({"type": "tool_use", "id": item_id, "name": "Image generation",
                                     "input": snippet(item.get("revisedPrompt") or "")})
                if done:
                    try:
                        if item.get("status") != "completed" or item.get("failure"):
                            raise ValueError("Codex image generation failed")
                        encoded = item.get("result") or ""
                        if not isinstance(encoded, str) or len(encoded) > 4 * ((self.MAX_GENERATED_IMAGE_BYTES + 2) // 3):
                            raise ValueError("Generated image exceeds 30 MB")
                        if encoded.startswith("data:"):
                            encoded = encoded.split(",", 1)[1]
                        data = await asyncio.to_thread(base64.b64decode, encoded, validate=True)
                        await self._publish_generated_image(chat, data)
                    except (ValueError, OSError, IndexError) as exc:
                        state["output_failed"] = True
                        await chat.emit({"type": "error", "text": f"Could not attach generated image: {exc}"})
                        await chat.emit({"type": "tool_result", "tool_use_id": item_id, "is_error": True,
                                         "content": "Generated image could not be attached."})
                    else:
                        await chat.emit({"type": "tool_result", "tool_use_id": item_id, "is_error": False,
                                         "content": "Generated image attached."})
            elif kind == "contextCompaction" and done:
                await chat.emit({"type": "text", "text": "Context compacted."})
            elif kind == "agentMessage" and done and item.get("questions"):
                # request_user_input_async is delivered as structured message
                # questions, not a JSON-RPC request. Its answer is new user input.
                question_id = f'async:{params["turnId"]}:{item_id}'
                pending = state.setdefault("async_questions", set())
                seen_questions = state.setdefault("seen_async_questions", set())
                if question_id not in seen_questions:
                    seen_questions.add(question_id)
                    pending.add(question_id)
                    questions = [{"header": "Question", "question": q["title"], "multiSelect": False,
                                  "options": [{"label": label, "description": ""} for label in q.get("options") or []]}
                                 for q in item["questions"]]
                    ask(question_id, {
                        "tool_name": "AskUserQuestion", "requires_user_interaction": True,
                        "input": {"questions": questions}, "codex_async": question_id,
                        "codex_thread_id": params["threadId"], "codex_state": state,
                    })
            elif kind == "agentMessage" and done and item.get("text", "").strip():
                await chat.emit({"type": "text", "text": item["text"]})
            elif kind in ("commandExecution", "fileChange", "mcpToolCall", "webSearch"):
                normalized = dict(item, type={"commandExecution": "command_execution", "fileChange": "file_change",
                                             "mcpToolCall": "mcp_tool_call", "webSearch": "web_search"}[kind],
                                  exit_code=item.get("exitCode"), aggregated_output=item.get("aggregatedOutput"))
                seen = state.setdefault("tools", set())
                if item_id not in seen:
                    seen.add(item_id)
                    await chat.emit({"type": "tool_use", "id": item_id, **self._tool_call(normalized)})
                if done:
                    await chat.emit({"type": "tool_result", "tool_use_id": item_id, **self._tool_result(normalized)})
        elif method == "error":
            msg = (params.get("error") or {}).get("message") or snippet(params)
            state["last_codex_error"] = msg
            await chat.emit({"type": "error", "text": msg})
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            # Async questions do not block model generation. Keep the server
            # and UI card alive if generation finishes before the person answers,
            # or while their answer is queued for turn/start.
            if turn.get("status") == "completed" and (
                    state.get("async_questions") or state.get("async_answers_inflight")):
                return
            state["result_received"] = True
            failed = turn.get("status") != "completed" or bool(state.get("output_failed"))
            state["failed"] = failed
            if turn.get("error"):
                msg = turn["error"].get("message") or snippet(turn["error"])
                if msg != state.get("last_codex_error"):
                    await chat.emit({"type": "error", "text": msg})
            await chat.emit({"type": "result", "is_error": failed, "subtype": turn.get("status"),
                             "num_turns": 1, "usage": state.get("usage", {}),
                             "context_tokens": chat.meta.get("context_tokens"),
                             "context_window": self.get_context_window(chat)})
            proc.stdin.close()

    async def inject(self, chat, proc, text, meta=None):
        """turn/steer appends input to the turn in flight; the app-server
        refuses it when expectedTurnId is not the active turn."""
        state = chat.turn_state
        if not state.get("turn_id") or state.get("result_received") or proc.stdin.is_closing():
            return False
        import uuid

        rpc_id = f"steer:{uuid.uuid4().hex[:8]}"
        state.setdefault("steering", {})[rpc_id] = (text, dict(meta) if meta else {})
        try:
            send_line(proc, {"id": rpc_id, "method": "turn/steer", "params": {
                "threadId": chat.meta["session_id"], "expectedTurnId": state["turn_id"],
                "input": [{"type": "text", "text": text}],
            }})
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            state["steering"].pop(rpc_id, None)
            return False
        return True

    async def answer_request(self, proc, req_id, request, answer):
        if question_id := request.get("codex_async"):
            state = request["codex_state"]
            state["async_questions"].discard(question_id)
            picked = answer.get("updatedInput", {}).get("answers", {})
            text = "Answers to your questions:\n" + "\n".join(f"{q}: {a}" for q, a in picked.items())
            if answer.get("behavior") != "allow":
                text = "No answer is available. Stop and report that this needs a person."
            rpc_id = f"answer:{question_id}"
            state.setdefault("async_answers_inflight", set()).add(rpc_id)
            send_line(proc, {"id": rpc_id, "method": "turn/start", "params": {
                "threadId": request["codex_thread_id"], "input": [{"type": "text", "text": text}],
            }})
            await proc.stdin.drain()
            return
        if method := request.get("codex_method"):
            allowed = answer.get("behavior") == "allow" and "allow" in request["allowed_decisions"]
            if method == "mcpServer/elicitation/request":
                result = {"action": "accept", "content": {}} if allowed else {"action": "decline"}
            elif method == "item/permissions/requestApproval":
                result = {"permissions": request["input"].get("permissions", {}) if allowed else {}, "scope": "turn"}
            else:
                available = request["input"].get("availableDecisions")
                denial = "cancel" if available is not None and "decline" not in available else "decline"
                result = {"decision": "accept" if allowed else denial}
            send_line(proc, {"id": request["codex_id"], "result": result})
            await proc.stdin.drain()
            return
        picked = answer.get("updatedInput", {}).get("answers", {})
        answers = {q["id"]: {"answers": [picked[q["question"]]] if q["question"] in picked else []}
                   for q in request["codex_questions"]}
        send_line(proc, {"id": request["codex_id"], "result": {"answers": answers}})
        await proc.stdin.drain()

    def record_limits(self, info: dict) -> bool:
        """Accept token_count payloads, rollout envelopes, or a limit snapshot.
        Exec's token usage is NOT plan utilization; only rate_limits is."""
        info = info.get("payload", info)
        info = info.get("rate_limits", info)
        if not isinstance(info, dict):
            return False
        windows = []
        for name in ("primary", "secondary"):
            w = info.get(name)
            if not isinstance(w, dict):
                continue
            used = w.get("used_percent", w.get("usedPercent"))
            if not isinstance(used, (int, float)) or not 0 <= used <= 100:
                continue
            window_id = {300: "five_hour", 10080: "seven_day"}.get(w.get("window_minutes", w.get("windowDurationMins")), name)
            windows.append({"id": window_id, "utilization": used / 100, "resets_at": w.get("resets_at", w.get("resetsAt"))})
        if not windows:
            return False
        status = "rejected" if info.get("rate_limit_reached_type", info.get("rateLimitReachedType")) or any(w["utilization"] >= 1 for w in windows) else "allowed"
        limits.update(self.id, status, windows)
        return True

    async def _catalog_request(self, method, params=None):
        """Read app-server metadata without starting a model turn."""
        proc = await asyncio.create_subprocess_exec(
            self.binary, "app-server", "--stdio", "-c", 'sandbox_mode="read-only"',
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            send_line(proc, {"id": "init", "method": "initialize", "params": {
                "clientInfo": {"name": "comfy_orchestrator_catalog", "version": "1"},
            }})
            await proc.stdin.drain()
            pages = []
            cursors = set()
            async with asyncio.timeout(10):
                async for line in proc.stdout:
                    event = json.loads(line)
                    if event.get("id") not in ("init", "metadata"):
                        continue
                    if event.get("error"):
                        raise RuntimeError(event["error"].get("message", "Codex metadata request failed"))
                    if event.get("id") == "init":
                        send_line(proc, {"method": "initialized"})
                    else:
                        result = event["result"]
                        if method != "model/list":
                            return result
                        pages.extend(result["data"])
                        cursor = result.get("nextCursor")
                        if not cursor:
                            return {"data": pages}
                        if cursor in cursors:
                            raise RuntimeError("Codex repeated a model catalog cursor")
                        cursors.add(cursor)
                        params = {**(params or {}), "cursor": cursor}
                    send_line(proc, {"id": "metadata", "method": method, "params": params or {}})
                    await proc.stdin.drain()
            raise RuntimeError("Codex returned no metadata")
        finally:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    async def fetch_models(self):
        result = await self._catalog_request("model/list", {"includeHidden": False})
        catalog = []
        for model in sorted(result["data"], key=lambda m: not m.get("isDefault", False)):
            if model.get("hidden"):
                continue
            model_id = model["model"]
            if model_id in {m["id"] for m in catalog}:
                continue
            catalog.append({
                "id": model_id, "label": model["displayName"],
                "efforts": [e["reasoningEffort"] for e in model["supportedReasoningEfforts"]],
            })
        return catalog

    def model_for(self, meta):
        # Catalog changes must never silently switch an existing chat's model.
        return meta.get("requested_model") or self.default_model

    async def probe_limits(self):
        result = await self._catalog_request("account/rateLimits/read")
        if not self.record_limits(result.get("rateLimits") or {}):
            raise RuntimeError("Codex returned no plan limits; previous reading retained.")

    @staticmethod
    def _tool_call(item: dict) -> dict:
        kind = item["type"]
        if kind == "command_execution":
            return {"name": "Bash", "input": snippet({"command": item.get("command")})}
        if kind == "file_change":
            return {"name": "Edit", "input": snippet([f"{c.get('kind')} {c.get('path')}" for c in item.get("changes") or []])}
        if kind == "mcp_tool_call":
            return {"name": f"mcp__{item.get('server')}__{item.get('tool')}", "input": snippet(item.get("arguments"))}
        return {"name": "WebSearch", "input": snippet({"query": item.get("query")})}

    @staticmethod
    def _tool_result(item: dict) -> dict:
        kind = item["type"]
        if kind == "command_execution":
            return {"is_error": item.get("exit_code") not in (0, None), "content": snippet(item.get("aggregated_output") or "")}
        if kind == "mcp_tool_call":
            failed = item.get("status") == "failed" or bool(item.get("error"))
            body = item.get("error") if failed else item.get("result")
            if isinstance(body, dict) and "content" in body:
                body = tool_result_text(body["content"])
            elif isinstance(body, dict) and "message" in body:
                body = body["message"]
            return {"is_error": failed, "content": snippet(body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str))}
        return {"is_error": item.get("status") == "failed", "content": item.get("status") or "done"}


# --- Antigravity ------------------------------------------------------------


class AgyProvider(Provider):
    """`agy -p --output-format stream-json`. Interactive questions (`ask_question`)
    and tool permission checks are handled via a PreToolUse lifecycle hook bridge
    that routes them to comfy-agent-runner's web UI.
    """

    id = "agy"
    label = "Antigravity"
    binary_env = "AGY_BIN"
    binary_name = "agy"
    # The manifest agy's own auto-updater reads (URL from the binary itself).
    login_args = ["login", "--no-browser"]
    login_status_args = ["login", "--status"]

    def login_env(self, staging):
        return {"HOME": str(staging)}

    def login_credential(self, staging):
        token = Path(".gemini/antigravity-cli/antigravity-oauth-token")
        return staging / token, Path.home() / token

    latest_version_url = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_amd64.json"
    models = [
        {"id": "gemini-3.8-flash", "label": "Gemini 3.8 Flash", "efforts": ["low", "medium", "high"], "group": "Gemini Models"},
        {"id": "gemini-4-argon", "label": "Gemini 4 Argon", "efforts": ["low", "medium", "high"], "orchestrator": "gemini-pro-orchestrator-g1-pro", "group": "Gemini 4 Argon"},
        {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5", "efforts": ["low", "medium", "high"], "group": "Claude and GPT models"},
        {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "efforts": ["low", "medium", "high"], "group": "Claude and GPT models"},
        {"id": "gpt-oss-120b", "label": "GPT-OSS 120B", "efforts": ["medium"], "group": "Claude and GPT models"},
    ]
    permission_modes = ["edits", "auto", "full", "plan"]
    interactive = True
    accepts_images = True
    # A project chat: edits-only (so a command is refused, not run), the
    # orchestrator's MCP from a workspace config. Two one-time settings belong
    # to the person, not to this code (an agent's permission rules and trusted
    # folders are theirs to grant): the workspace must be trusted, and MCP
    # calls allowed -- _check_project_setup says exactly what to add.
    supports_project = True
    efforts = ["low", "medium", "high", "xhigh", "max"]
    supports_fast = False
    supports_compact = True
    ACP_MODES = {"default": "default", "acceptEdits": "accept-edits", "auto": "auto", "plan": "plan"}
    SETTINGS = Path.home() / ".gemini/antigravity-cli/settings.json"
    MCP_RULE = "mcp(orchestrator/*)"
    # One fixed folder for every project chat (they share the same MCP
    # server), so there is a single path to trust instead of one per chat.
    PROJECT_DIR = DATA_DIR / "agy-project"
    EFFORT_ORDER = {e: i for i, e in enumerate(("low", "medium", "high", "xhigh", "max"))}
    EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh|max)$")
    LABEL_EFFORT_RE = re.compile(r"\s+\((?:Low|Medium|High|XHigh|Max)\)$", re.IGNORECASE)
    ORCHESTRATOR_PLANNER_RE = re.compile(r"^Orchestrator\s+\((.+)\)$", re.IGNORECASE)

    @staticmethod
    def limit_group(model_id: str) -> str:
        """Which usage-limit pool an Antigravity model draws from."""
        if model_id == "gemini-4-argon" or model_id.endswith("-argon"):
            return "Gemini 4 Argon"
        if model_id.startswith("gemini-"):
            return "Gemini Models"
        return "Claude and GPT models"

    @staticmethod
    def catalog_from(text: str) -> list[dict]:
        """Collapse `agy models` rows (`<id>-<effort>  <Label> (<Effort>)`) into
        one entry per base model with its supported efforts, and pair
        `Orchestrator (<Planner>)` rows onto their matching planner model as
        `orchestrator: <id>` rather than listing them as separate models."""
        by_id: dict[str, dict] = {}
        orchestrators: list[tuple[str, str]] = []
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            raw_id, raw_label = parts[0], parts[1].strip()
            orch_m = AgyProvider.ORCHESTRATOR_PLANNER_RE.match(raw_label)
            if orch_m or raw_id.startswith("gemini-pro-orchestrator-"):
                planner = (orch_m.group(1).strip().lower() if orch_m else raw_id.rsplit("-", 1)[-1].lower())
                orchestrators.append((raw_id, planner))
                continue
            m = AgyProvider.EFFORT_SUFFIX_RE.search(raw_id)
            if m:
                effort = m.group(1)
                base_id = raw_id[:m.start()]
                base_label = AgyProvider.LABEL_EFFORT_RE.sub("", raw_label)
            else:
                effort = None
                base_id = raw_id
                base_label = raw_label
            entry = by_id.get(base_id)
            if not entry:
                entry = {
                    "id": base_id,
                    "label": base_label,
                    "efforts": [],
                    "group": AgyProvider.limit_group(base_id),
                }
                by_id[base_id] = entry
            if effort and effort not in entry["efforts"]:
                entry["efforts"].append(effort)
        catalog = list(by_id.values())
        for entry in catalog:
            entry["efforts"].sort(key=lambda e: AgyProvider.EFFORT_ORDER.get(e, 99))
        for orch_id, planner in orchestrators:
            target = next(
                (e for e in catalog if e["id"].endswith(f"-{planner}") or e["label"].lower().endswith(f" {planner}")),
                None,
            )
            if target:
                target["orchestrator"] = orch_id
        return catalog

    async def fetch_models(self) -> list[dict]:
        proc = await asyncio.create_subprocess_exec(
            self.binary, "models",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(20):
                out, _ = await proc.communicate()
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        if proc.returncode != 0:
            raise RuntimeError(f"agy models exited with code {proc.returncode}")
        return self.catalog_from(out.decode("utf-8", errors="replace"))

    @staticmethod
    def context_window(model: str) -> int:
        base = re.sub(r"-(low|medium|high|xhigh|max)$", "", model or "")
        if "gemini" in base:
            return 1_048_576
        if "claude" in base:
            return 200_000
        if "gpt" in base:
            return 128_000
        return 1_048_576

    def get_context_window(self, chat) -> int:
        if chat.meta.get("context_model") == self.model_for(chat.meta) and chat.meta.get("context_window"):
            return chat.meta["context_window"]
        return self.context_window(self.model_for(chat.meta))

    def get_context_tokens(self, chat) -> int | None:
        session_id = chat.meta.get("session_id")
        if not session_id:
            return None
        try:
            p = Path.home() / ".gemini/antigravity-cli/brain" / session_id / ".system_generated/logs/transcript.jsonl"
            if not p.exists():
                return None
            size = p.stat().st_size
            with p.open("rb") as f:
                f.seek(max(0, size - 131072))
                lines = f.read().decode("utf-8", errors="replace").splitlines()
            for line in reversed(lines):
                if '"input_tokens"' in line:
                    data = json.loads(line)
                    inp = data.get("input_tokens") or 0
                    cache = data.get("cache_read_tokens") or 0
                    if inp or cache:
                        return inp + cache
        except Exception:
            pass
        return None

    @classmethod
    def _brain_dirs_for_session(cls, session_id: str | None) -> list[Path]:
        if not session_id:
            return []
        base = Path.home() / ".gemini/antigravity-cli/brain"
        main_dir = base / session_id
        if not main_dir.is_dir():
            return []
        dirs = [main_dir]
        transcript = main_dir / ".system_generated/logs/transcript.jsonl"
        if transcript.is_file():
            try:
                size = transcript.stat().st_size
                with transcript.open("rb") as f:
                    f.seek(max(0, size - 262144))
                    content = f.read().decode("utf-8", errors="replace")
                for sub_id in re.findall(r'conversationId[\"\\]+:\s*[\"\\]+([0-9a-fA-F-]{36})', content):
                    sub_dir = base / sub_id
                    if sub_dir.is_dir() and sub_dir not in dirs:
                        dirs.append(sub_dir)
            except OSError:
                pass
        return dirs

    async def _scan_and_publish_images(self, chat) -> None:
        session_id = chat.meta.get("session_id")
        if not session_id:
            return
        dirs = await asyncio.to_thread(self._brain_dirs_for_session, session_id)
        for bdir in dirs:
            for root, dirnames, filenames in os.walk(bdir):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fname in sorted(filenames):
                    if fname.startswith("."):
                        continue
                    p = Path(root) / fname
                    if p.is_symlink() or not p.is_file():
                        continue
                    if p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                        continue
                    try:
                        if p.stat().st_size > self.MAX_GENERATED_IMAGE_BYTES or p.stat().st_size == 0:
                            continue
                        data = await asyncio.to_thread(p.read_bytes)
                        await self._publish_generated_image(chat, data)
                    except (OSError, ValueError):
                        continue

    async def recover_outputs(self, chat) -> None:
        await self._scan_and_publish_images(chat)

    def model_for(self, meta: dict) -> str:
        requested = meta.get("requested_model")
        if not requested:
            return self.default_model
        # A chat that had an Orchestrator variant stored directly as its model
        # maps to the underlying planner model (with orchestrator_for true).
        for m in self.models:
            if m.get("orchestrator") == requested:
                return m["id"]
        if requested in self.model_ids:
            return requested
        base = self.EFFORT_SUFFIX_RE.sub("", requested)
        return base or self.default_model

    def orchestrator_for(self, meta: dict) -> bool:
        requested = meta.get("requested_model")
        if requested and any(m.get("orchestrator") == requested for m in self.models):
            return True
        return super().orchestrator_for(meta)

    def cwd(self, chat, spec, default):
        return self.PROJECT_DIR if spec.isolated else default

    def _ensure_hooks_setup(self) -> None:
        try:
            HOOKS_CONFIG.parent.mkdir(parents=True, exist_ok=True)
            try:
                data = json.loads(HOOKS_CONFIG.read_text())
            except (OSError, ValueError):
                data = {}
            bridge_cmd = f"python3 {BRIDGE_SCRIPT}"
            data["comfy-runner-bridge"] = {
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": bridge_cmd,
                                "timeout": 3600,
                            }
                        ],
                    }
                ]
            }
            tmp = HOOKS_CONFIG.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2))
            tmp.replace(HOOKS_CONFIG)
        except OSError:
            pass

    def prompt_for(self, chat, spec: TurnSpec, text: str) -> str:
        sess_id = chat.meta.get("session_id")
        id_part = f'chat_id="{chat.id}"' + (f' or session_id="{sess_id}"' if sess_id else '')
        media_context = (f"Current Orchestrator chat_id: {chat.id}. To show an existing asset to the person, "
                         f"use MCP show_in_chat({id_part}, asset_id=<asset id>).")
        if chat.meta.get("session_started"):
            return f"{text}\n\n{media_context}"
        return (
            f"{spec.system_prompt}\n{media_context}\n"
            "When you need clarification or a decision from the user, use the ask_question tool. "
            "If an action is refused or denied, explain clearly and proceed without that action."
            + ("" if spec.isolated else " Read CLAUDE.md in the repo root first.")
            + f"\n\n---\n{text}"
        )

    def _check_project_setup(self, spec) -> None:
        self.PROJECT_DIR.mkdir(parents=True, exist_ok=True)
        config = self.PROJECT_DIR / ".agents" / "mcp_config.json"
        config.parent.mkdir(exist_ok=True)
        config.write_text(json.dumps({"mcpServers": {"orchestrator": {
            "serverUrl": spec.mcp_url,
            "headers": {"Authorization": f"Bearer {spec.mcp_token}"},
        }}}))
        config.chmod(0o600)
        try:
            settings = json.loads(self.SETTINGS.read_text())
        except (OSError, ValueError):
            settings = {}
        missing = []
        if str(self.PROJECT_DIR) not in settings.get("trustedWorkspaces", []):
            missing.append(f'add "{self.PROJECT_DIR}" to "trustedWorkspaces"')
        if self.MCP_RULE not in (settings.get("permissions") or {}).get("allow", []):
            missing.append(f'add "{self.MCP_RULE}" to "permissions" -> "allow"')
        if missing:
            raise SetupError(
                f"Antigravity project chats need a one-time setting in {self.SETTINGS}: " + "; ".join(missing)
                + ". (Headless, it can't ask, so without them it refuses the folder and the MCP tools.)"
            )

    def launch(self, chat, spec, text, images):
        if spec.isolated:
            self._check_project_setup(spec)
        self._ensure_hooks_setup()
        # A project chat is MCP-only: the hook bridge refuses commands outright
        # ("project"), where a dev chat's "edits" would ask the person.
        mode = "project" if spec.isolated else self.mode_for(chat.meta)
        model = self.model_for(chat.meta)
        orch_model = self.orchestrator_model(model) if self.orchestrator_for(chat.meta) else None
        effort = None if orch_model else self.effort_for(chat.meta)
        if orch_model:
            args = [self.binary, "--output-format", "stream-json", "--model", orch_model, "--dangerously-skip-permissions"]
        elif effort:
            # Strip model suffix (-low/-medium/-high/-xhigh/-max) so it doesn't conflict with --effort
            base_model = re.sub(r"-(low|medium|high|xhigh|max)$", "", model)
            args = [self.binary, "--output-format", "stream-json", "--model", base_model, "--effort", effort, "--dangerously-skip-permissions"]
        else:
            args = [self.binary, "--output-format", "stream-json", "--model", model, "--dangerously-skip-permissions"]
        if chat.meta.get("session_started"):
            args += ["--conversation", chat.meta["session_id"]]
        token = next(iter(TOKENS), "")
        env = {
            "COMFY_AGENT_RUNNER_IPC": f"http://127.0.0.1:{RUNNER_PORT}/hooks/pre-tool",
            "COMFY_CHAT_ID": chat.id,
            "COMFY_PERMISSION_MODE": mode or "edits",
            "COMFY_IPC_TOKEN": token,
        }
        prompt_text = text
        if images:
            img_list = "\n".join(f"- {p}" for p in images)
            prompt_text = (
                f"{text}\n\n"
                f"[Attached images:\n{img_list}\n"
                "Please use the read_file tool to inspect the image file(s).]"
            )
        # `-p=...` (not `-p ...`): the CLI takes the next argument as the
        # prompt even when it is a flag.
        return Launch(args + [f"-p={self.prompt_for(chat, spec, prompt_text)}"], env=env)

    @staticmethod
    def _parse_reset_seconds(text: str) -> int | None:
        m = re.search(r"Resets in\s+(?:(\d+)d)?\s*(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?", text, re.IGNORECASE)
        if not m:
            return None
        days = int(m.group(1) or 0)
        hours = int(m.group(2) or 0)
        minutes = int(m.group(3) or 0)
        seconds = int(m.group(4) or 0)
        total = days * 86400 + hours * 3600 + minutes * 60 + seconds
        return total if total > 0 else None

    def record_quota_error(self, model: str, error_text: str) -> bool:
        seconds = self._parse_reset_seconds(error_text)
        if seconds is None and "429" not in error_text and "RESOURCE_EXHAUSTED" not in error_text and "quota reached" not in error_text.lower():
            return False
        resets_at = int(time.time() + (seconds or 0)) if seconds else None
        new_window = {"id": model, "utilization": 1.0, "resets_at": resets_at}
        existing = limits.data.get(self.id, {}).get("windows", [])
        updated = [w for w in existing if w.get("id") != model]
        updated.append(new_window)
        limits.update(self.id, "rejected", updated)
        return True

    def record_limits(self, info: dict) -> bool:
        """Parse structured quota data from /usage command."""
        windows = []
        for g in info.get("groups", []):
            group_name = g.get("name")
            for b in g.get("buckets", []):
                rem = b.get("remaining_fraction")
                disabled = bool(b.get("disabled"))
                utilization = round(1.0 - rem, 4) if rem is not None else None
                resets_at = None
                if reset_time := b.get("reset_time"):
                    try:
                        resets_at = int(datetime.fromisoformat(reset_time.replace("Z", "+00:00")).timestamp())
                    except (ValueError, TypeError):
                        pass
                windows.append({
                    "id": b.get("id"),
                    "label": b.get("name") or b.get("id"),
                    "group": group_name,
                    "utilization": utilization,
                    "resets_at": resets_at,
                    "disabled": disabled,
                })
        if not windows:
            return False
        status = "rejected" if any(w["utilization"] is not None and w["utilization"] >= 1.0 and not w.get("disabled") for w in windows) else "allowed"
        limits.update(self.id, status, windows)
        return True

    async def probe_limits(self):
        """Read account limits from agy slash-command /usage."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        proc = await asyncio.create_subprocess_exec(
            self.binary, "-p=/usage", "--mode", "plan", "--output-format", "stream-json",
            cwd=DATA_DIR, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 30)
        except asyncio.TimeoutError:
            proc.kill()
            raise
        for line in out.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("event") == "command_result":
                cmd = e.get("command") or {}
                if cmd.get("name") == "usage" and self.record_limits(cmd.get("data") or {}):
                    return
        raise RuntimeError("Antigravity returned no usage limits; previous reading retained.")

    async def begin(self, chat, proc, spec, text, images):
        if not spec.remote:
            await super().begin(chat, proc, spec, text, images)
            return
        chat.turn_state["remote"] = True
        chat.turn_state["expects_result"] = True
        prompt_blocks: list[dict] = []
        if text or not images:
            prompt_blocks.append({"type": "text", "text": text})
        for path in images:
            mime, encoded = inline_image(path)
            prompt_blocks.append({"type": "image", "data": encoded, "mimeType": mime})
        chat.turn_state["rpc_input"] = prompt_blocks
        model = self.model_for(chat.meta)
        orch_model = self.orchestrator_model(model) if self.orchestrator_for(chat.meta) else None
        target_model = orch_model or re.sub(r"-(low|medium|high|xhigh|max)$", "", model)
        effort = None if orch_model else self.effort_for(chat.meta)
        acp_mode = self.ACP_MODES.get(chat.meta.get("permission_mode") or "default", "default")
        cfg_steps: list[list[str]] = [["model", target_model]]
        if effort:
            cfg_steps.append(["thought_level", effort])
        cfg_steps.append(["mode", acp_mode])
        chat.turn_state["acp_config"] = cfg_steps
        send_line(proc, {"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {
            "protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "comfy_orchestrator", "version": "1"},
        }})
        await proc.stdin.drain()

    async def answer_request(self, proc, req_id, request, answer):
        if "acp_id" in request:
            options = request.get("acp_options") or {}
            if answer.get("behavior") != "allow":
                choice = options.get("deny")
            elif "updatedPermissions" in answer and "allow_session" in options:
                choice = options["allow_session"]
            else:
                choice = options.get("allow") or options.get("allow_session")
            if choice is None:
                send_line(proc, {"jsonrpc": "2.0", "id": request["acp_id"], "result": {"outcome": {"outcome": "cancelled"}}})
            else:
                send_line(proc, {"jsonrpc": "2.0", "id": request["acp_id"], "result": {"outcome": {"outcome": "selected", "optionId": choice}}})
            await proc.stdin.drain()
            return
        await super().answer_request(proc, req_id, request, answer)

    async def switch_mode(self, proc, mode):
        sid = getattr(proc, "_acp_session_id", None)
        acp_mode = self.ACP_MODES.get(mode)
        if not sid or not acp_mode or not proc.stdin or proc.stdin.is_closing():
            return
        import uuid

        send_line(proc, {
            "jsonrpc": "2.0", "id": f"mode-{uuid.uuid4().hex[:8]}",
            "method": "session/set_config_option",
            "params": {"sessionId": sid, "configId": "mode", "value": acp_mode},
        })
        await proc.stdin.drain()

    async def _flush_acp_text(self, chat) -> None:
        buf = chat.turn_state.pop("acp_text", "")
        chat.turn_state.pop("acp_message_id", None)
        if buf and buf.strip():
            await chat.emit({"type": "text", "text": buf})

    @staticmethod
    def _acp_tool_output(update: dict) -> str:
        raw = update.get("rawOutput")
        if raw is not None:
            return snippet(raw)
        content = update.get("content")
        if isinstance(content, list):
            parts = []
            for c in content:
                if isinstance(c, dict):
                    inner = c.get("content") if isinstance(c.get("content"), dict) else c
                    if inner.get("type") == "text" and inner.get("text"):
                        parts.append(str(inner["text"]))
            if parts:
                return snippet("\n".join(parts))
        return str(update.get("status") or "done")

    async def _send_next_acp_step(self, chat, proc) -> None:
        state = chat.turn_state
        sid = state.get("acp_session_id") or chat.meta.get("session_id")
        cfg_steps = state.get("acp_config") or []
        if cfg_steps:
            config_id, value = cfg_steps.pop(0)
            send_line(proc, {
                "jsonrpc": "2.0", "id": f"cfg:{config_id}",
                "method": "session/set_config_option",
                "params": {"sessionId": sid, "configId": config_id, "value": value},
            })
        else:
            blocks = state.pop("rpc_input", None) or []
            send_line(proc, {
                "jsonrpc": "2.0", "id": "prompt",
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": blocks},
            })
        await proc.stdin.drain()

    async def _on_acp_event(self, chat, proc, e, ask) -> None:
        state: dict = chat.turn_state
        method, params = e.get("method"), e.get("params") or {}
        if method and "id" in e:
            if method == "session/request_permission":
                await self._flush_acp_text(chat)
                tc = params.get("toolCall") or {}
                opts = params.get("options") or []
                option_map: dict[str, str] = {}
                for o in opts:
                    if not isinstance(o, dict) or not o.get("optionId"):
                        continue
                    kind = o.get("kind") or ""
                    if kind == "allow_once":
                        option_map.setdefault("allow", o["optionId"])
                    elif kind == "allow_always":
                        option_map.setdefault("allow_session", o["optionId"])
                    elif kind in ("reject_once", "reject_always"):
                        option_map.setdefault("deny", o["optionId"])
                if "allow" not in option_map and opts and isinstance(opts[0], dict):
                    first_id = opts[0].get("optionId")
                    if first_id and first_id not in option_map.values():
                        option_map["allow"] = first_id
                allowed = [d for d in ("allow", "allow_session", "deny") if d in option_map] or ["deny"]
                raw_input = tc.get("rawInput") if tc.get("rawInput") is not None else (tc.get("args") or {})
                args = tc.get("args") if isinstance(tc.get("args"), dict) else (raw_input if isinstance(raw_input, dict) else {})
                desc = str(args.get("toolSummary") or args.get("description") or tc.get("title") or "")[:2000]
                turn_id = getattr(getattr(proc, "run", None), "id", None) or state.setdefault("acp_turn_id", uuid.uuid4().hex[:12])
                ask(f"acp:{turn_id}:{e['id']}", {
                    "tool_name": tc.get("name") or tc.get("kind") or "Tool",
                    "description": desc,
                    "input": raw_input,
                    "allowed_decisions": allowed,
                    "acp_id": e["id"],
                    "acp_options": option_map,
                })
            else:
                send_line(proc, {"jsonrpc": "2.0", "id": e["id"], "error": {"code": -32601, "message": f"Unsupported client request: {method}"}})
                await proc.stdin.drain()
                await chat.emit({"type": "error", "text": f"Antigravity requested unsupported interaction: {method}"})
            return

        if not method and "id" in e:
            req_id = str(e["id"])
            if req_id.startswith("mode-"):
                return
            if e.get("error"):
                if req_id == "cfg:thought_level":
                    await self._send_next_acp_step(chat, proc)
                    return
                await self._flush_acp_text(chat)
                msg = (e["error"].get("message") if isinstance(e["error"], dict) else None) or snippet(e["error"])
                self.record_quota_error(self.model_for(chat.meta), msg)
                state["failed"] = True
                await chat.emit({"type": "error", "text": msg})
                if req_id == "prompt":
                    state["result_received"] = True
                    await chat.emit({
                        "type": "result", "is_error": True, "subtype": "error",
                        "context_tokens": chat.meta.get("context_tokens"),
                        "context_window": self.get_context_window(chat),
                    })
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
                return
            result = e.get("result") or {}
            if req_id == "init":
                send_line(proc, {
                    "jsonrpc": "2.0", "id": "session",
                    "method": "session/resume" if chat.meta.get("session_started") else "session/new",
                    "params": {},
                })
                await proc.stdin.drain()
            elif req_id == "session":
                sid = result.get("sessionId")
                self.adopt_session(chat, sid)
                if sid:
                    state["acp_session_id"] = sid
                    proc._acp_session_id = sid
                if current_model := (result.get("models") or {}).get("currentModelId"):
                    chat.meta["model"] = current_model
                    if hasattr(chat, "save_meta"):
                        chat.save_meta()
                await self._send_next_acp_step(chat, proc)
            elif req_id.startswith("cfg:"):
                await self._send_next_acp_step(chat, proc)
            elif req_id == "prompt":
                await self._flush_acp_text(chat)
                stop_reason = result.get("stopReason") or "end_turn"
                state["result_received"] = True
                failed = stop_reason not in ("end_turn", "max_tokens") and not getattr(chat, "stop_requested", False)
                if failed:
                    state["failed"] = True
                    await chat.emit({"type": "error", "text": f"Antigravity turn ended with stop reason: {stop_reason}"})
                await chat.emit({
                    "type": "result", "is_error": failed, "subtype": stop_reason,
                    "num_turns": 1, "usage": result.get("usage"),
                    "context_tokens": chat.meta.get("context_tokens"),
                    "context_window": self.get_context_window(chat),
                })
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
            return

        if method == "session/update":
            upd = params.get("update") or {}
            kind = upd.get("sessionUpdate")
            if kind == "agent_message_chunk":
                content = upd.get("content") or {}
                if content.get("type") == "text" and content.get("text"):
                    msg_id = upd.get("messageId")
                    if msg_id and state.get("acp_message_id") and state["acp_message_id"] != msg_id:
                        await self._flush_acp_text(chat)
                    if msg_id:
                        state["acp_message_id"] = msg_id
                    state["acp_text"] = state.get("acp_text", "") + content["text"]
            elif kind in ("tool_call", "tool_call_update"):
                tool_id = upd.get("toolCallId")
                if not tool_id:
                    return
                seen = state.setdefault("seen_tools", set())
                if tool_id not in seen:
                    seen.add(tool_id)
                    await self._flush_acp_text(chat)
                    raw_input = upd.get("rawInput") if upd.get("rawInput") is not None else (upd.get("args") or {})
                    await chat.emit({
                        "type": "tool_use", "id": tool_id,
                        "name": upd.get("name") or upd.get("kind") or "Tool",
                        "input": snippet(raw_input),
                    })
                status = upd.get("status")
                done = state.setdefault("done_tools", set())
                if status in ("completed", "failed", "error", "cancelled") and tool_id not in done:
                    done.add(tool_id)
                    await chat.emit({
                        "type": "tool_result", "tool_use_id": tool_id,
                        "is_error": status != "completed",
                        "content": self._acp_tool_output(upd),
                    })
            elif kind == "usage_update":
                used, size = upd.get("used"), upd.get("size")
                changed = False
                if isinstance(used, int) and not isinstance(used, bool) and used >= 0:
                    chat.meta["context_tokens"] = used
                    changed = True
                if isinstance(size, int) and not isinstance(size, bool) and size > 0:
                    chat.meta["context_window"] = size
                    chat.meta["context_model"] = self.model_for(chat.meta)
                    changed = True
                if changed and hasattr(chat, "save_meta"):
                    chat.save_meta()

    async def on_event(self, chat, proc, e, ask):
        if chat.turn_state.get("remote"):
            await self._on_acp_event(chat, proc, e, ask)
            return
        t = e.get("event")
        state: dict = chat.turn_state
        if t == "init":
            self.adopt_session(chat, e.get("conversation_id"))
            chat.meta["model"] = (e.get("init") or {}).get("model") or chat.meta.get("model")
            await self._scan_and_publish_images(chat)
        elif t == "step_update":
            s = e.get("step_update") or {}
            if u := s.get("usage"):
                inp = u.get("input_tokens") or 0
                cache = u.get("cache_read_tokens") or 0
                if inp or cache:
                    chat.meta["context_tokens"] = inp + cache
            kind, step, status = s.get("step_type"), s.get("step_index"), s.get("state")
            if kind == "agent_response":
                state.setdefault("text", {})[step] = state.get("text", {}).get(step, "") + (s.get("text_delta") or "")
                if status == "DONE" and state["text"][step].strip():
                    await chat.emit({"type": "text", "text": state["text"][step]})
            elif kind == "tool":
                info = s.get("tool_info") or {}
                tool_id = f"{chat.id}:{step}"
                if status == "ACTIVE":
                    await chat.emit({"type": "tool_use", "id": tool_id, "name": s.get("tool_name") or info.get("name"), "input": snippet(info.get("parameters"))})
                elif status in ("DONE", "ERROR"):
                    error = (info.get("error") or {}).get("message") if status == "ERROR" else None
                    await chat.emit({"type": "tool_result", "tool_use_id": tool_id, "is_error": status == "ERROR", "content": snippet(error or "done")})
                    await self._scan_and_publish_images(chat)
        elif t == "result":
            await self._scan_and_publish_images(chat)
            r = e.get("result") or {}
            denied = [d.get("display_name") or d.get("action") for d in r.get("denied_actions") or []]
            if denied:
                await chat.emit({
                    "type": "error",
                    "text": f"Antigravity can't ask for permission when run headless, so it refused: {', '.join(map(str, denied))}. "
                    "Switch this chat's mode to Full to let it run commands.",
                })
            err_msg = r.get("error")
            if err_msg:
                self.record_quota_error(self.model_for(chat.meta), err_msg)
            if r.get("status") != "SUCCESS" or err_msg:
                state["failed"] = True
                await chat.emit({"type": "error", "text": err_msg or f"Antigravity turn ended with status {r.get('status')}"})
            if ctx := self.get_context_tokens(chat):
                chat.meta["context_tokens"] = ctx
            if hasattr(chat, "save_meta"):
                chat.save_meta()
            await chat.emit({
                "type": "result",
                "is_error": r.get("status") != "SUCCESS",
                "subtype": r.get("status"),
                "duration_ms": int(r["duration_seconds"] * 1000) if r.get("duration_seconds") is not None else None,
                "num_turns": r.get("num_turns"),
                "usage": r.get("usage"),
                "context_tokens": chat.meta.get("context_tokens"),
                "context_window": self.context_window(self.model_for(chat.meta)),
            })


DEFAULT_PROVIDER = "claude"
PROVIDERS: dict[str, Provider] = {p.id: p for p in (ClaudeProvider(), CodexProvider(), AgyProvider())}


def provider_of(chat) -> Provider:
    """Chats created before providers existed have no `provider`: Claude."""
    return PROVIDERS[chat.meta.get("provider") or DEFAULT_PROVIDER]
