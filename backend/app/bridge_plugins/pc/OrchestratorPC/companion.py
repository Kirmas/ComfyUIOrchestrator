"""Orchestrator PC: runs Claude Code, Codex and Antigravity on this computer for
the orchestrator's Agent tab. Standard library only.

The program dials out to the orchestrator and opens no port. The server sends
descriptions of what to run, never commands: this program builds the command
line itself, starts only locally configured agents in folders named here
on the PC, and never in a mode that skips the permission questions -- those go
to the person as Allow / Deny. It replaces itself with the version the paired
orchestrator serves (updater.py). Close the window and all of it stops.

The other half is agent_runner/pc_link.py in the orchestrator.
"""
import argparse
import hashlib
import io
import json
import os
import platform
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

# Python's embeddable build does not put the script's own folder on the path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_desktop  # noqa: E402
import agy_pc  # noqa: E402
import codex_desktop  # noqa: E402
import codex_pc  # noqa: E402
import desktop_chats  # noqa: E402
import mcp_servers  # noqa: E402
import updater  # noqa: E402
import windows_pc  # noqa: E402
from common import HERE, Config, ServerError, call  # noqa: E402
from wsclient import WSClient, WSClosed  # noqa: E402

VERSION = "1.8.0"
WINDOWS = os.name == "nt"
MODES = ("default", "acceptEdits", "auto")  # auto: Claude's own safety check decides, and may still ask
RELEASES = "https://downloads.claude.ai/claude-code-releases"
AGENT = "/api/bridge/device/agent"
DESKTOP_EVERY_S = float(os.environ.get("DESKTOP_EVERY_S") or 15)
BATCH_BYTES = 2 * 1024 * 1024


def log(text: str) -> None:
    print(time.strftime("%H:%M:%S"), text, flush=True)


# --- Claude itself ---------------------------------------------------------


def claude_path(cfg: Config) -> Path:
    return Path(cfg.values["claude"]) if cfg.values.get("claude") else cfg.data / "bin" / "claude.exe"


def claude_env(cfg: Config) -> dict:
    """The person's own Claude Code folder (memory, CLAUDE.md, skills, login)
    unless they said no here; then a separate one next to this program."""
    if cfg.values.get("share_claude"):
        return dict(os.environ)
    return {**os.environ, "CLAUDE_CONFIG_DIR": str(cfg.data / "claude")}


def install_claude(cfg: Config) -> None:
    target = claude_path(cfg)
    if target.is_file():
        return
    if not WINDOWS:
        sys.exit("No claude found; name one with --claude")
    with urlopen(f"{RELEASES}/latest", timeout=30) as r:
        version = r.read().decode().strip()
    if not version.replace(".", "").replace("-", "").isalnum():
        sys.exit("Unexpected answer from the Claude download site")
    with urlopen(f"{RELEASES}/{version}/manifest.json", timeout=30) as r:
        checksum = json.load(r)["platforms"]["win32-x64"]["checksum"]
    log(f"Downloading Claude {version} (once)...")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp, digest, done = target.with_suffix(".part"), hashlib.sha256(), 0
    with urlopen(f"{RELEASES}/{version}/win32-x64/claude.exe", timeout=60) as r, tmp.open("wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            print(f"\r  {done >> 20} MB", end="", flush=True)
    print()
    if digest.hexdigest() != checksum:
        tmp.unlink()
        sys.exit("The downloaded Claude is damaged (wrong checksum). Run start.cmd again.")
    tmp.replace(target)


def logged_in(cfg: Config) -> bool:
    try:
        return subprocess.run([str(claude_path(cfg)), "auth", "status"], env=claude_env(cfg), capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# --- One turn --------------------------------------------------------------


class Turn:
    def __init__(self, cfg: Config, spec: dict, desktop: desktop_chats.DesktopChats | None = None,
                 codex_chats: codex_desktop.CodexChats | None = None,
                 agy_chats: agy_desktop.AgyChats | None = None):
        self.cfg, self.spec = cfg, spec
        self.provider = spec.get("provider", "claude")
        self.desktop = desktop if self.provider == "claude" else None
        self.codex_chats = codex_chats
        self.agy_chats = agy_chats if self.provider == "agy" else None
        self.codex: codex_pc.Session | None = None
        self.agy: agy_pc.Session | None = None
        self.path = f"{AGENT}/runs/{spec['run_id']}"
        self.out: queue.Queue = queue.Queue()
        self.proc: subprocess.Popen | None = None
        self.killed = False
        self.held = False  # by an idle Claude Desktop, which won't see this turn

    def run(self) -> None:
        try:
            self.proc = self._start()
        except Exception as exc:  # noqa: BLE001 -- the person must see why, on the page
            self._post(1, {"stderr": f"{exc}\n", "exit": 1})
            return
        readers = [threading.Thread(target=self._read, args=(name,), daemon=True) for name in ("stdout", "stderr")]
        for r in readers:
            r.start()
        threading.Thread(target=self._feed, daemon=True).start()
        threading.Thread(target=self._finish, args=(readers,), daemon=True).start()
        self._send_output()

    def _start(self) -> subprocess.Popen:
        cfg, spec = self.cfg, self.spec
        if self.provider == "claude" and cfg.values.get("use_claude", True):
            modes = MODES
        elif self.provider == "codex" and cfg.values.get("use_codex", WINDOWS):
            modes = codex_pc.MODES
        elif self.provider == "agy" and cfg.values.get("use_agy", WINDOWS):
            modes = agy_pc.MODES
        else:
            raise ValueError("This agent is not enabled on this PC (start.cmd --setup).")
        if spec["permission_mode"] not in modes:
            raise ValueError(f"Permission mode {spec['permission_mode']!r} is not allowed on this PC.")
        task = spec.get("task")
        folder = Path(spec["folder"])
        if task:
            if folder.resolve().parent != cfg.tasks.resolve():
                raise ValueError("The task's folder is not in this program's tasks folder.")
            self._unpack_task(folder, task)
        elif not cfg.allowed(folder):
            raise ValueError(f"{folder} is not among the folders allowed on this PC (start.cmd --setup).")
        if not folder.is_dir():
            raise ValueError(f"{folder} does not exist on this PC.")
        inbox = cfg.inbox / spec["chat_id"]
        inbox.mkdir(parents=True, exist_ok=True)
        for ref in spec.get("files") or []:
            self._fetch(ref, inbox)
        if self.desktop and spec.get("in_desktop"):
            self.held = self.desktop.before_turn(spec["session_id"], spec["desktop_seen"])
        others = self._other_folders()
        if self.provider == "codex":
            if spec.get("in_desktop"):
                if not self.codex_chats:
                    raise ValueError("Sharing Codex chats is off on the PC. Run setup-codex.cmd.")
                self.codex_chats.before_turn(spec)
            self.codex = codex_pc.Session(cfg, spec, others)
            command, env = self.codex.launch()
        elif self.provider == "agy":
            if spec.get("in_desktop"):
                if not self.agy_chats:
                    raise ValueError("Sharing Antigravity chats is off on the PC. Run setup-agy.cmd.")
                self.agy_chats.before_turn(spec)
            self.agy = agy_pc.Session(cfg, spec, others)
            command, env = self.agy.launch()
        else:
            command, env = self._command(inbox, others), claude_env(cfg)
            if others:  # their CLAUDE.md counts too
                env["CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD"] = "1"
        return subprocess.Popen(
            command, cwd=folder, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}),
        )

    def _other_folders(self) -> list[str]:
        """The rest of the project this chat is in. Decided here, not by the page."""
        project = None if self.spec.get("task") else self.cfg.project_of(self.spec["folder"])
        here = Path(self.spec["folder"]).resolve()
        return [f for f in (project or {"folders": []})["folders"]
                if Path(f).is_dir() and Path(f).resolve() != here and Path(f).resolve() not in here.parents]

    def _command(self, inbox: Path, others: list[str] | None = None) -> list[str]:
        cfg, spec = self.cfg, self.spec
        if others is None:
            others = self._other_folders()
        chat = spec["chat_id"]
        run_dir = cfg.data / "run"
        run_dir.mkdir(exist_ok=True)
        mcp = run_dir / f"{chat}.json"
        shared = cfg.values.get("share_claude")
        # Claude Code finds its own servers and connectors; Claude Desktop's it doesn't know.
        servers = mcp_servers.usable() if shared else {}
        mcp.write_text(json.dumps({"mcpServers": {
            **servers,
            # The token is this one chat's, not the site's.
            "orchestrator": {"type": "http", "url": f"{cfg.server}/mcp/", "headers": {"Authorization": f"Bearer {spec['mcp_token']}"}},
            "pc": {"command": sys.executable, "args": ["-X", "utf8", str(HERE / "pc_tools.py"), str(cfg.data), chat, spec["folder"]]},
        }}), "utf-8")
        if not WINDOWS:
            mcp.chmod(0o600)
        args = [
            str(claude_path(cfg)), "-p",
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--model", spec["model"],
            "--permission-mode", spec["permission_mode"], "--permission-prompt-tool", "stdio",
            *([] if shared else ["--strict-mcp-config"]), "--mcp-config", str(mcp),
            # Not the screenshot tool: it shows whatever is on the screen, so it asks.
            "--allowedTools", "mcp__orchestrator", "mcp__pc__send_file", "mcp__pc__get_asset", "mcp__pc__return_code",
            "--add-dir", str(inbox), *others,
            "--append-system-prompt", spec["system_prompt"] + (
                "\nThis folder is part of a project; its other folders, yours to use as well: " + "; ".join(others) + "\n" if others else ""),
            "--resume" if spec["resume"] else "--session-id", spec["session_id"],
        ]
        if spec.get("effort"):
            args += ["--effort", spec["effort"]]
        if spec.get("fast"):
            args += ["--settings", json.dumps({"fastMode": True})]
        return args

    def _fetch(self, ref: str, inbox: Path) -> None:
        folder, name = ref.split("/", 1)
        target = inbox / folder / name
        if target.exists() or target.resolve().parent.parent != inbox.resolve():
            return
        data, _ = call(self.cfg, "GET", f"{AGENT}/chats/{self.spec['chat_id']}/files/{folder}/{quote(name, safe='')}", raw=True, timeout=600)
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(data)

    def _unpack_task(self, folder: Path, task: dict) -> None:
        """Put the sent source into <task>/src. What a build left there stays;
        a file from the previous round that is gone from this one is removed."""
        note = folder / "sent.json"
        before = json.loads(note.read_text("utf-8")) if note.is_file() else {}
        if before.get("sent") == task["sent"]:
            return
        data, _ = call(self.cfg, "GET", f"{AGENT}/chats/{self.spec['chat_id']}/task", raw=True, timeout=600)
        src = folder / "src"
        src.mkdir(parents=True, exist_ok=True)
        hashes = {}
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                target = src / info.filename
                if info.is_dir() or src.resolve() not in target.resolve().parents:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                content = zf.read(info)
                hashes[info.filename] = hashlib.sha256(content).hexdigest()
                if not target.is_file() or target.read_bytes() != content:  # an untouched date keeps the build cache valid
                    target.write_bytes(content)
        for gone in set(before.get("files", {})) - set(hashes):
            (src / gone).unlink(missing_ok=True)
        note.write_text(json.dumps({"sent": task["sent"], "files": hashes}), "utf-8")

    # Input: long-polled, applied once each, in order.
    def _feed(self) -> None:
        after = 0
        while self.proc.poll() is None:
            try:
                items = call(self.cfg, "GET", f"{self.path}/input?after={after}")
            except ServerError:  # the turn is over there, or this PC was revoked
                self.kill()
                return
            except OSError:
                time.sleep(2)
                continue
            for item in items:
                after = item["seq"]
                try:
                    if item["type"] == "stdin":
                        self._stdin(item["data"])
                    elif item["type"] == "eof":
                        self.proc.stdin.close()
                    elif item["type"] == "kill":
                        self.kill()
                except (OSError, ValueError):  # it ended meanwhile
                    pass

    def _stdin(self, data: str) -> None:
        if self.codex:
            try:
                data = self.codex.prepare(data)
            except (ValueError, KeyError, TypeError, AttributeError):
                self.out.put(("stderr", "The PC refused an invalid Codex request.\n"))
                self.kill()
                return
        elif self.agy:
            try:
                data = self.agy.prepare(data)
            except (ValueError, KeyError, TypeError, AttributeError):
                self.out.put(("stderr", "The PC refused an invalid Antigravity request.\n"))
                self.kill()
                return
        else:
            for line in data.splitlines():
                request = json.loads(line).get("request") or {}
                if request.get("subtype") == "set_permission_mode" and request.get("mode") not in MODES:
                    log("Refused a permission mode that is not allowed here.")
                    return
        self.proc.stdin.write(data.encode())
        self.proc.stdin.flush()

    def kill(self) -> None:
        if self.killed or self.proc is None or self.proc.poll() is not None:
            return
        self.killed = True
        if WINDOWS:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True)
        else:
            os.killpg(self.proc.pid, signal.SIGTERM)

    # Output: whole lines, batched, each batch repeated until the server has it.
    def _read(self, name: str) -> None:
        for line in getattr(self.proc, name):
            decoded = line.decode("utf-8", "replace")
            if self.codex and name == "stdout" and not self.codex.thread_id:
                self.codex.observe(decoded)
            elif self.agy and name == "stdout" and not self.agy.session_id:
                self.agy.observe(decoded)
            self.out.put((name, decoded))

    def _finish(self, readers: list[threading.Thread]) -> None:
        code = self.proc.wait()
        for r in readers:
            r.join(10)  # something it left running may still hold the pipe
        self.out.put(("exit", code))

    def _send_output(self) -> None:
        seq = 0
        while True:
            batch: dict = {}
            size = 0
            name, value = self.out.get()
            while True:
                if name == "exit":
                    batch.update(self.last_words(value))
                    break
                batch[name] = batch.get(name, "") + value
                size += len(value)
                if size > BATCH_BYTES:
                    break
                try:
                    name, value = self.out.get(timeout=0.05)
                except queue.Empty:
                    break
            seq += 1
            if seq == 1 or "exit" in batch:
                offset = datetime.now().astimezone().utcoffset()
                if offset is not None:
                    batch["utc_offset_minutes"] = int(offset.total_seconds() / 60)
            if not self._post(seq, batch) or "exit" in batch:
                return

    def last_words(self, code: int) -> dict:
        """With how far the transcript got: the page saw this turn already."""
        if self.agy and self.agy_chats and self.agy.session_id and not self.spec.get("task"):
            return {"exit": code, "tail": self.agy_chats.tail(self.agy.session_id, self.spec["folder"])}
        try:
            return {"exit": code, "tail": desktop_chats.tail(self.spec["session_id"]) if self.desktop else "", "held": self.held}
        except OSError:
            return {"exit": code}

    def _post(self, seq: int, batch: dict) -> bool:
        while True:
            try:
                call(self.cfg, "POST", f"{self.path}/output", {"seq": seq, **batch})
                return True
            except ServerError:
                self.kill()
                return False
            except OSError:
                time.sleep(2)


# --- The connection --------------------------------------------------------


class Companion:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.turns: dict[str, Turn] = {}
        self.lock = threading.Lock()
        self.problem = ""
        self.providers: list[str] = []
        self.connected = False
        # Only when it is the same Claude: a separate one can't open Desktop's chats.
        self.desktop = (desktop_chats.DesktopChats(cfg, log)
                        if cfg.values.get("use_claude", True) and cfg.values.get("share_claude") else None)
        self.codex_chats = codex_desktop.CodexChats(cfg) if cfg.values.get("share_codex") else None
        self.agy_chats = agy_desktop.AgyChats(cfg) if cfg.values.get("share_agy") else None
        self.sharing = False

    def share_chats(self, provider: str, desktop) -> None:
        last_problem = ""
        while True:
            time.sleep(DESKTOP_EVERY_S if self.connected else 1)
            if not self.connected or provider not in self.providers:
                continue
            try:
                desktop.sync(lambda: {s["session_id"] for t in list(self.turns.values()) if t.provider == provider and (s := t.spec)})
                problem = ""
            except Exception as exc:  # noqa: BLE001 -- the chats themselves don't depend on it
                problem = str(exc)
            if problem and problem != last_problem:
                log(f"Could not compare chats with {provider}: {problem}")
            last_problem = problem

    def hello(self) -> dict:
        cfg = self.cfg
        desktop_chats.follow(cfg)
        features = ["agent", "codex", "agy"]
        if self.codex_chats:
            features.append("codex_chats")
        if self.agy_chats:
            features.append("agy_chats")
        if WINDOWS:
            features += ["view", "pc_control"]
        startup = None
        if WINDOWS and cfg.data == HERE / "data":
            try:
                startup = windows_pc.autostart()
            except OSError as exc:
                log(f"Cannot read the Windows startup setting: {exc}")
        return {"type": "hello", "version": VERSION, "features": features,
                "pc": {"folders": cfg.folders, "projects": cfg.projects, "inbox": str(cfg.inbox), "tasks": str(cfg.tasks),
                       "problem": self.problem, "providers": self.providers, "autostart": startup}}

    def control(self, action: str) -> None:
        if not WINDOWS:
            raise ValueError("Only Windows PCs support these controls.")
        if action == "shutdown":
            # Never wait behind a pending launch or an update and shut down later.
            if not self.lock.acquire(blocking=False):
                raise ValueError("Orchestrator PC is busy. Try again when it is idle.")
            try:
                if any(t.spec for t in self.turns.values()):
                    raise ValueError("A PC chat is working. Wait for it to finish or stop it first.")
                windows_pc.shutdown()
            finally:
                self.lock.release()
        elif action in ("autostart_on", "autostart_off") and self.cfg.data == HERE / "data":
            windows_pc.set_autostart(action == "autostart_on")
        else:
            raise ValueError("Unsupported PC action.")

    def pick_up(self) -> None:
        """Ask which turns wait for this PC and start the ones not running yet."""
        with self.lock:
            try:
                specs = call(self.cfg, "GET", f"{AGENT}/runs")
            except (OSError, ServerError) as exc:
                log(f"Could not ask for work: {exc}")
                return
            for spec in specs:
                if spec["run_id"] in self.turns:
                    continue
                turn = Turn(self.cfg, spec, self.desktop, self.codex_chats, self.agy_chats)
                self.turns[spec["run_id"]] = turn
                if spec["started"]:
                    # Ours, from before this program was restarted: Claude went with it.
                    turn._post(10**9, {"stderr": "The companion program on the PC was restarted during the turn.\n", **turn.last_words(1)})
                    turn.spec = {}
                    continue
                threading.Thread(target=self._work, args=(turn,), daemon=True).start()

    def _work(self, turn: Turn) -> None:
        log(f"{turn.provider} started in {turn.spec['folder']}")
        self._keep_awake(True)
        try:
            turn.run()
        finally:
            log(f"{turn.provider} finished")
            turn.spec = {}
            self._keep_awake(any(t.spec for t in self.turns.values()))
        self.update()

    def update(self) -> None:
        """Become the version the orchestrator serves, but never during a turn."""
        with self.lock:  # no turn can start meanwhile
            if any(t.spec for t in self.turns.values()):
                return  # asked again when it ends
            try:
                if not updater.update(self.cfg, log):
                    return
            except Exception as exc:  # noqa: BLE001 -- the version that runs goes on working
                log(f"Could not update: {exc}")
                return
            if not os.environ.get("ORCHESTRATOR_PC_LOOP"):
                log("Updated. Close this window and run start.cmd to use the new version.")
                return
            log("Updated, starting again...")
            os._exit(updater.RESTART)  # not the main thread, which waits for the server

    def welcome(self) -> None:
        self.update()
        self.pick_up()

    @staticmethod
    def _keep_awake(on: bool) -> None:
        """No sleep in the middle of a turn (the screen may turn off)."""
        if WINDOWS and on:
            import ctypes

            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)  # until this turn's thread ends

    def stop(self) -> None:
        for turn in self.turns.values():
            turn.kill()

    def serve(self) -> None:
        """Stay connected; returns only when the key no longer works."""
        delay, told = 2, False
        if not self.sharing:
            self.sharing = True
            for provider, desktop in (("claude", self.desktop), ("codex", self.codex_chats), ("agy", self.agy_chats)):
                if desktop:
                    threading.Thread(target=self.share_chats, args=(provider, desktop), daemon=True).start()
        while True:
            self.connected = False
            try:
                ws = WSClient(self.cfg.server.replace("http", "ws", 1) + "/api/bridge/device/ws",
                              {"Authorization": f"Bearer {self.cfg.values['key']}"}, read_timeout=60)
                self.providers = []
                self.problem = ""
                if self.cfg.values.get("use_claude", True):
                    if logged_in(self.cfg):
                        self.providers.append("claude")
                    else:
                        self.problem = "Claude is not logged in on this PC (run start.cmd --setup)"
                if codex_pc.ready(self.cfg):
                    self.providers.append("codex")
                elif self.cfg.values.get("use_codex"):
                    log("Codex CLI is not ready. Run setup-codex.cmd to install or sign in.")
                if agy_pc.ready(self.cfg):
                    self.providers.append("agy")
                elif self.cfg.values.get("use_agy"):
                    log("Antigravity CLI is not ready. Run setup-agy.cmd to download or sign in.")
                ws.send_text(json.dumps(self.hello()))
                threading.Thread(target=self._ping, args=(ws,), daemon=True).start()
                self._listen(ws)
            except WSClosed as exc:
                if exc.code == 4401:
                    log(exc.reason or "This PC's key is no longer valid")
                    return
            except (OSError, ValueError):
                pass
            if self.connected:
                told, delay = False, 2
            if not told:
                log("No connection to the orchestrator, trying again...")
                told = True
            time.sleep(delay)
            delay = min(delay * 1.5, 20)

    def _listen(self, ws: WSClient) -> None:
        while True:
            msg = json.loads(ws.recv_text())
            if msg.get("type") == "welcome":
                self.connected = True
                log(f"Connected to {self.cfg.server}. Leave this window open; close it to turn everything off.")
                if self.problem:
                    log(self.problem)
                threading.Thread(target=self.welcome, daemon=True).start()
            elif msg.get("type") == "agent":
                threading.Thread(target=self.pick_up, daemon=True).start()
            elif msg.get("type") == "pc_control":
                result = {"type": "result", "request_id": msg.get("request_id"), "ok": True}
                try:
                    self.control(msg.get("action"))
                    log(f"Request from Orchestrator: {msg['action']}")
                except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    result.update(ok=False, message=str(exc))
                ws.send_text(json.dumps(result))
            elif msg.get("type") == "view":
                threading.Thread(target=self._view, args=(ws, msg), daemon=True).start()

    @staticmethod
    def _ping(ws: WSClient) -> None:
        try:
            while True:
                time.sleep(20)
                ws.send_text('{"type":"ping"}')
        except OSError:
            pass

    @staticmethod
    def _view(ws: WSClient, msg: dict) -> None:
        """The page's 🖥 button: a picture of the screen or of one window."""
        import win_capture

        def reply(**body):
            ws.send_text(json.dumps({"type": "view", **body}))

        try:
            if msg.get("op") == "start":
                reply(op="windows", windows=win_capture.window_titles())
            elif msg.get("op") == "still":
                title = msg.get("window")
                png = win_capture.capture(title)
                reply(op="context", context={"window": title or "whole screen"})
                ws.send_binary(b"\x01" + png)
        except Exception as exc:  # noqa: BLE001
            reply(op="error", message=str(exc))


# --- First run -------------------------------------------------------------


def ask(question: str) -> str:
    try:
        return input(question).strip()
    except EOFError:
        return ""


def set_server(cfg: Config, server: str) -> None:
    server = server.rstrip("/")
    if server and "://" not in server:
        server = "http://" + server
    if server and server != cfg.server:
        cfg.save(server=server, key="")  # a key is for one orchestrator only


def pair(cfg: Config, name: str) -> None:
    cfg.save(key="")
    asked = call(cfg, "POST", "/api/bridge/device/pair", {"app": "pc", "name": name})
    print(f"\n  Open the orchestrator's Settings page and approve \"{name}\".\n  The code there must be: {asked['code']}\n", flush=True)
    while True:
        time.sleep(2)
        try:
            answer = call(cfg, "POST", f"/api/bridge/device/pair/{asked['request_id']}/poll", {"secret": asked["secret"]})
        except OSError:
            continue
        if answer["status"] == "approved":
            cfg.save(key=answer["key"])
            log("Approved.")
            return
        if answer["status"] != "pending":
            sys.exit("The request was denied." if answer["status"] == "denied" else "The request expired. Run start.cmd again.")


def folders_to_project(cfg: Config) -> None:
    """Folders named before there were projects: they are one. The same folders
    are an environment in Claude Desktop: it is that one. If not, it starts in
    the folder the person uses most there."""
    folders = cfg.values.get("folders") or []
    if cfg.projects or not folders:
        return
    theirs = desktop_chats.projects()
    same = {os.path.normcase(f) for f in folders}
    if found := next((p for p in theirs if {os.path.normcase(f) for f in p["folders"]} == same), None):
        cfg.save(projects=[found])
        return
    used = [os.path.normcase(p["folders"][0]) for p in theirs]
    order = {f: used.index(os.path.normcase(f)) if os.path.normcase(f) in used else len(used) for f in folders}
    folders = sorted(folders, key=order.get)
    cfg.save(projects=[{"name": Path(folders[0]).name, "folders": folders}])


def ask_projects(cfg: Config) -> None:
    """What Claude may work in: the projects already in Claude Desktop, or, when
    there are none (or they are not wanted), folders that become one."""
    mine = cfg.projects
    if mine:
        print("\nProjects open to the page now:")
        for p in mine:
            print(f"  {p['name']}: " + "; ".join(p["folders"]))
    found = [p for p in desktop_chats.projects() if not all(cfg.allowed(f) for f in p["folders"])]
    if cfg.values.get("use_codex", WINDOWS) and cfg.values.get("share_codex"):
        other = {os.path.normcase(str(Path(p["folders"][0]).resolve())) for p in found}
        found += [p for p in codex_desktop.projects(cfg) if not cfg.allowed(p["folders"][0])
                  and os.path.normcase(str(Path(p["folders"][0]).resolve())) not in other]
    if cfg.values.get("use_agy", WINDOWS) and cfg.values.get("share_agy"):
        other = {os.path.normcase(str(Path(p["folders"][0]).resolve())) for p in found}
        found += [p for p in agy_desktop.projects(cfg) if not cfg.allowed(p["folders"][0])
                  and os.path.normcase(str(Path(p["folders"][0]).resolve())) not in other]
    if found:
        print("\nDesktop projects" + (" that are not open to the page yet:" if mine else ":"))
        for n, p in enumerate(found, 1):
            print(f"  {n}. {p['name']}: " + "; ".join(p["folders"]))
        if any(p.get("desktop") for p in found):
            print("  (A folder you add to one of its environments there later is open to the page as well.)")
        answer = ask("Agents from the page may work in them? Enter = all, or their numbers (1 3), or n = none: ").lower()
        numbers = {int(w) for w in answer.replace(",", " ").split() if w.isdigit()}
        chosen = [p for n, p in enumerate(found, 1) if not answer or answer in ("y", "yes", "\u0442\u0430\u043a") or n in numbers]
        if chosen:
            cfg.save(projects=[*mine, *chosen])
            return
    if cfg.projects and ask("Add a project of your own? [y/N]: ").lower() not in ("y", "yes", "\u0442\u0430\u043a"):
        return
    print("\nFolders of the project, one per line (drag a folder into this window), the main one first. Empty line = done.")
    folders = []
    while line := ask("  folder: ").strip('"'):
        path = Path(line)
        if not path.is_dir():
            print("  There is no such folder.")
        elif desktop_chats.is_drive(line):
            print("  Not a whole drive, please.")
        else:
            folders.append(str(path.resolve()))
    if folders:
        name = ask(f"Name of the project [{Path(folders[0]).name}]: ") or Path(folders[0]).name
        cfg.save(projects=[*(p for p in cfg.projects if p["name"] != name), {"name": name, "folders": folders}])


def ask_claude(cfg: Config) -> None:
    """Be the Claude the person already has on this PC, or a separate clean one."""
    print("\nChats from the page can work just like your own Claude on this PC: the same memory, CLAUDE.md,"
          "\nskills, connectors, MCP servers and permission rules (what you always allow there won't ask on the page).")
    same = ask("Do that? [Y/n]: ").lower() not in ("n", "no", "\u043d", "\u043d\u0456")
    cfg.save(share_claude=same)
    if not same:
        return
    for name, launch in mcp_servers.desktop_servers().items():
        why = mcp_servers.problem(launch)
        print(f"  MCP from Claude Desktop: {name}" + (f" -- cannot be used, {why}" if why else ""))


def main() -> None:
    p = argparse.ArgumentParser(description="Claude, Codex and Antigravity on this PC, driven from the Orchestrator page")
    p.add_argument("--version", action="version", version=VERSION)
    p.add_argument("--setup", action="store_true", help="change the address, the projects or enabled agents")
    p.add_argument("--setup-codex", action="store_true", help="enable Codex CLI and sign in on this PC")
    p.add_argument("--codex", help="use this Codex CLI")
    p.add_argument("--setup-agy", action="store_true", help="enable Antigravity CLI and sign in on this PC")
    p.add_argument("--agy", help="use this Antigravity CLI")
    p.add_argument("--data", type=Path, default=HERE / "data")
    p.add_argument("--server")
    p.add_argument("--folder", action="append", help="a folder of the project (instead of being asked), the main one first")
    p.add_argument("--claude", help="use this claude instead of downloading one")
    p.add_argument("--name", default=platform.node() or "PC")
    a = p.parse_args()
    cfg = Config(a.data.resolve())
    fresh = not cfg.values
    for d in (cfg.data, cfg.inbox, cfg.tasks):
        d.mkdir(parents=True, exist_ok=True)

    if a.server:
        set_server(cfg, a.server)
    elif a.setup or not cfg.server:
        set_server(cfg, ask(f"Orchestrator address (for example 192.168.0.3:8000) [{cfg.server}]: "))
    if not cfg.server:
        sys.exit("The address is needed.")
    if a.claude:
        cfg.save(claude=shutil.which(a.claude) or a.claude, use_claude=True)
    if a.codex or a.setup_codex or a.agy or a.setup_agy:
        changes: dict = {"use_claude": cfg.values.get("use_claude", not fresh)}
        if a.codex or a.setup_codex:
            changes["use_codex"] = True
            if a.codex:
                changes["codex"] = shutil.which(a.codex) or a.codex
        if a.agy or a.setup_agy:
            changes["use_agy"] = True
            if a.agy:
                changes["agy"] = shutil.which(a.agy) or a.agy
        cfg.save(**changes)
    elif sys.stdin.isatty() and (a.setup or fresh):
        choice = ask("Agents (space-separated): 1 = Claude, 2 = Codex, 3 = Antigravity, all. Enter keeps current (initially Claude): ").lower()
        if fresh and not choice:
            choice = "1"
        if choice == "all":
            cfg.save(use_claude=True, use_codex=True, use_agy=True)
        elif picked := {w for w in choice.replace(",", " ").split() if w in ("1", "2", "3")}:
            cfg.save(use_claude="1" in picked, use_codex="2" in picked, use_agy="3" in picked)
    use_claude = cfg.values.get("use_claude", True)
    if cfg.values.get("use_codex") and sys.stdin.isatty() and (a.setup or a.setup_codex or fresh):
        codex_pc.setup(cfg, ask)
        if codex_pc.ready(cfg):
            print("Codex uses your local profile, including its MCP servers, permissions and login.")
            share = ask("Also show existing Codex conversations in the allowed folders on the page? [Y/n]: ")
            cfg.save(share_codex=share.lower() not in ("n", "no", "н", "ні"))
    if cfg.values.get("use_agy") and sys.stdin.isatty() and (a.setup or a.setup_agy or fresh):
        agy_pc.setup(cfg, ask, log)
        if agy_pc.ready(cfg):
            print("Antigravity uses your local Google sign-in and ~/.gemini/config/ MCP servers.")
            share = ask("Also show existing Antigravity Desktop conversations in the allowed folders on the page? [Y/n]: ")
            cfg.save(share_agy=share.lower() not in ("n", "no", "н", "ні"))
    if use_claude:
        install_claude(cfg)
    if a.folder:
        folders = [str(Path(f).resolve()) for f in a.folder]
        cfg.save(projects=[{"name": Path(folders[0]).name, "folders": folders}])
    folders_to_project(cfg)
    if a.setup or not cfg.projects or (a.setup_codex and cfg.values.get("share_codex")) or (a.setup_agy and cfg.values.get("share_agy")):
        ask_projects(cfg)
    if use_claude and sys.stdin.isatty() and (a.setup or "share_claude" not in cfg.values):
        ask_claude(cfg)
    if use_claude and sys.stdin.isatty() and not a.setup_codex and not a.setup_agy and (a.setup or fresh or not cfg.values.get("key")) and not logged_in(cfg):
        log("Log in to Claude (a browser window opens)...")
        subprocess.run([str(claude_path(cfg)), "auth", "login"], env=claude_env(cfg))

    companion = Companion(cfg)
    try:
        while True:
            if not cfg.values.get("key"):
                pair(cfg, a.name)
            companion.serve()
            cfg.save(key="")
    except KeyboardInterrupt:
        pass
    except (ServerError, OSError) as exc:
        sys.exit(f"The orchestrator at {cfg.server} did not accept the request: {exc}")
    finally:
        companion.stop()


if __name__ == "__main__":
    main()
