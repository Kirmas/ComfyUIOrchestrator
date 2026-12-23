"""Claude-on-the-PC end to end, without a PC and without spending tokens.

    cd backend && .venv/bin/python ../scripts/pc_companion_test.py [--claude PATH | --desktop]

--desktop: only the chats shared with Claude Desktop (its files and its idle
process are played here; the real Desktop is a Windows program).

Starts its own orchestrator and runner (scratch database, free ports), downloads
the companion the way the person does (the zip), runs it here, pairs it, and
drives chats through the public API. `claude` is played by fake_claude() below,
which speaks the CLI's real stream-json and calls the companion's real MCP tools.
Checks: folder rules, a picture and a file going there, a file coming back,
Allow / Deny, a message mid-turn, Stop, an orchestrator restart mid-turn, a
runner restart mid-turn (output, an open question, Stop), the
companion restarting mid-turn, a code task with its result, and that one PC's
key opens nothing of another's.
"""
import asyncio
import base64
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def remember(home: Path, session: str, who: str, text: str, **extra) -> None:
    path = home / ".claude/projects/some-folder" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{time.time_ns() // 1000 % 1000000:06d}Z"
    with path.open("a") as f:
        f.write(json.dumps({"type": who, "timestamp": ts, "uuid": str(time.time_ns()), "message": {"content": [{"type": "text", "text": text}]}, **extra}) + "\n")


# --- the pretend claude ----------------------------------------------------
def fake_claude() -> None:
    args = sys.argv[1:]
    if args[:2] == ["auth", "status"]:
        return
    out = lambda **m: print(json.dumps(m), flush=True)  # noqa: E731
    say = lambda t: out(type="assistant", message={"content": [{"type": "text", "text": t}]})  # noqa: E731
    lines = iter(sys.stdin)
    json.loads(next(lines))  # initialize
    content = json.loads(next(lines))["message"]["content"]
    pictures = [c for c in content if c["type"] == "image"] if isinstance(content, list) else []
    text = content if isinstance(content, str) else "".join(c.get("text", "") for c in content)
    out(type="system", subtype="init", model="fake", mcp_servers=[])
    say(f"cwd={os.getcwd()} pictures={len(pictures)} resumed={'--resume' in args} mode={args[args.index('--permission-mode') + 1]}")
    if "[dirs]" in text:
        start = args.index("--add-dir") + 1
        say("dirs=" + " ".join(args[start:next(i for i in range(start, len(args)) if args[i].startswith("--"))]) + " md=" + os.environ.get("CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD", ""))

    def tool(name: str, **arguments) -> str:
        servers = json.loads(Path(args[args.index("--mcp-config") + 1]).read_text())["mcpServers"]
        asks = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}}]
        res = subprocess.run([servers["pc"]["command"], *servers["pc"]["args"]], input="\n".join(map(json.dumps, asks)) + "\n",
                             capture_output=True, text=True, check=True)
        return " ".join(c.get("text", "") for c in json.loads(res.stdout.splitlines()[-1])["result"]["content"])

    if home := os.environ.get("FAKE_HOME"):  # keep a transcript, like the real one
        session = args[args.index("--resume" if "--resume" in args else "--session-id") + 1]
        remember(Path(home), session, "user", text)
        remember(Path(home), session, "assistant", "answer to " + text)
        say("answer to " + text)
    if "[file]" in text:
        path = text.split("directory):\n- ")[1].split(" (")[0]
        say("file says " + Path(path).read_text())
    if "[send]" in text:
        Path("shot.txt").write_text("from the pc")
        say(tool("send_file", path="shot.txt", caption="here"))
        say(tool("send_file", path="/etc/hostname"))
    if "[get]" in text:
        say(tool("get_asset", asset_id=text.split("[get]")[1].split()[0]))
    if "[ask]" in text:
        out(type="control_request", request_id="q1", request={"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "build", "description": "Збирає плагін"}})
        answer = json.loads(next(lines))["response"]["response"]
        say("answer " + answer["behavior"])
    if "[listen]" in text:
        say("heard " + json.loads(next(lines))["message"]["content"][0]["text"])
    if "[hang]" in text:
        time.sleep(300)
    if "[slow]" in text:
        for i in range(8):
            say(f"tick {i}")
            time.sleep(1)
    if "[task]" in text:
        Path("src/a.txt").write_text("fixed")
        Path("src/sub/new.txt").write_text("new")
        Path("src/gone.txt").unlink(missing_ok=True)
        Path("src/Binaries").mkdir(exist_ok=True)
        Path("src/Binaries/x.dll").write_text("built")
        say(tool("return_code", report="built and checked"))
    out(type="result", subtype="success", is_error=False)
    for _ in lines:
        pass


if os.environ.get("FAKE_CLAUDE"):
    fake_claude()
    sys.exit(0)

import httpx  # noqa: E402

TOKEN = "pc-test-token"
H = {"Authorization": f"Bearer {TOKEN}"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


API_PORT, RUNNER = free_port(), free_port()
BASE = f"http://127.0.0.1:{API_PORT}"
TMP = Path(tempfile.mkdtemp(prefix="pc_test_"))
procs: dict[str, subprocess.Popen] = {}
HOME = TMP / "home"
DESKTOP = "--desktop" in sys.argv
COMPANION_ENV = {"HOME": str(HOME), "FAKE_HOME": str(HOME), "APPDATA": str(HOME / "Roaming"), "FAKE_DESKTOP": str(TMP / "links"), "DESKTOP_EVERY_S": "1"} if DESKTOP else {}


def spawn(name: str, args: list, cwd: Path, env: dict) -> None:
    log = (TMP / f"{name}.log").open("a")
    procs[name] = subprocess.Popen(args, cwd=cwd, env={**os.environ, **env}, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)


def kill(name: str) -> None:
    p = procs.pop(name, None)
    if p and p.poll() is None:
        os.killpg(p.pid, signal.SIGTERM)
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)


API_ENV = {"DATABASE_URL": f"sqlite+aiosqlite:///{TMP}/t.db", "MEDIA_DIR": str(TMP / "media"), "LOG_DIR": str(TMP / "logs"),
           "CACHE_DIR": str(TMP / "cache"), "API_TOKEN": TOKEN, "AGENT_RUNNER_URL": f"http://127.0.0.1:{RUNNER}",
           "AGENT_MCP_URL": f"{BASE}/mcp/"}


def start_api() -> None:
    spawn("api", [REPO / "backend/.venv/bin/uvicorn", "app.main:app", "--port", str(API_PORT), "--host", "127.0.0.1", "--timeout-graceful-shutdown", "1"], REPO / "backend", API_ENV)


def start_runner() -> None:
    spawn("runner", [REPO / "agent_runner/.venv/bin/uvicorn", "runner:app", "--port", str(RUNNER), "--host", "127.0.0.1", "--timeout-graceful-shutdown", "1"], REPO / "agent_runner",
          {"RUNNER_TOKENS": TOKEN, "RUNNER_DATA_DIR": str(TMP / "runner"), "RUNNER_PORT": str(RUNNER), "RUNNER_DEV_ENABLED": "1",
           "RUNNER_DEV_REPO": str(TMP / "repo"), "CLAUDE_BIN": str(TMP / "claude"), "CODEX_BIN": "/nonexistent", "AGY_BIN": "/nonexistent"})


def start_companion(claude: str) -> None:
    # the interpreter of the system, as on the PC: nothing but the standard library
    # and the loop of start.cmd around it
    spawn("companion", ["/bin/sh", "-c", 'while :; do "$@"; [ $? = 75 ] || exit; done', "sh", "/usr/bin/python3", "-I", TMP / "OrchestratorPC/companion.py", "--data", TMP / "pcdata", "--server", BASE,
                        *([] if DESKTOP else ["--folder", TMP / "work", "--folder", TMP / "second"]), "--claude", claude, "--name", "TEST-PC"], TMP, {"ORCHESTRATOR_PC_LOOP": "1", **COMPANION_ENV})


def environment(name: str, *more: Path) -> None:
    """The one environment of Claude Desktop: starts in work, with more folders."""
    path = HOME / "Roaming/Claude/ccd-session-presets.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"byAccount": {"acc": {"presets": [
        {"id": "e1", "name": name, "target": {"kind": "local", "cwd": str(TMP / "work"), "additionalFolders": [str(f) for f in more]}}]}}}))


def check(ok, what: str) -> None:
    print(("ok   " if ok else "FAIL ") + what, flush=True)
    if not ok:
        for f in [*TMP.glob("runner/chats/*/events.jsonl"), *TMP.glob("*.log")]:
            print(f"--- {f.name}\n" + "\n".join(f.read_text(errors="replace").splitlines()[-15:]))
        raise SystemExit(1)


async def main() -> None:
    real = sys.argv[sys.argv.index("--claude") + 1] if "--claude" in sys.argv else None
    fake = TMP / "claude"
    fake.write_text(f"#!/bin/sh\nFAKE_CLAUDE=1 exec /usr/bin/python3 {Path(__file__).resolve()} \"$@\"\n")
    fake.chmod(0o755)
    (TMP / "work").mkdir()
    (TMP / "second").mkdir()
    (TMP / "repo").mkdir()
    env = {**os.environ, **API_ENV}
    subprocess.run([REPO / "backend/.venv/bin/python", "-c",
                    "import asyncio\nfrom app.db.base import engine, Base\nimport app.db.models\n"
                    "async def m():\n async with engine.begin() as c: await c.run_sync(Base.metadata.create_all)\nasyncio.run(m())"],
                   cwd=REPO / "backend", env=env, check=True)
    start_api()
    start_runner()
    async with httpx.AsyncClient(base_url=BASE, headers=H, timeout=60) as http:
        async def until(fn, what, seconds=30):
            end = time.time() + seconds
            while time.time() < end:
                try:
                    if (v := await fn()):
                        return v
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.3)
            check(False, what)

        async def api_up():
            return (await http.get("/api/agent-chats/kinds")).status_code == 200
        await until(api_up, "servers start")

        z = TMP / "pc.zip"
        z.write_bytes((await http.get("/api/bridge/plugins/pc.zip")).content)
        zipfile.ZipFile(z).extractall(TMP)
        if DESKTOP:
            (TMP / "pcdata").mkdir()
            # settings from before there were projects; the same folders are an environment in Desktop
            (TMP / "pcdata/config.json").write_text(json.dumps({"share_claude": True, "folders": [str(TMP / "second"), str(TMP / "work")]}))
            environment("work", TMP / "second")
        start_companion(real or str(fake))

        async def approve():
            for r in (await http.get("/api/bridge/pairing")).json():
                return (await http.post(f"/api/bridge/pairing/{r['id']}/approve")).status_code == 200
        await until(approve, "the companion asks to pair")

        async def connected():
            return next((c for c in (await http.get("/api/bridge/clients")).json() if c["app"] == "pc"), None)
        pc = await until(connected, "the companion connects")
        check(pc["projects"] == [{"name": "work", "folders": [str(TMP / "work"), str(TMP / "second")]}] and not pc["problem"], "connected, offers its project")

        async def new_chat(**extra):
            return await http.post("/api/agent-chats", json={"kind": "pc", "model": "haiku", "pc_client_id": pc["id"], "folder": str(TMP / "work"), **extra})
        check((await new_chat(folder="/etc")).status_code == 400, "a folder that PC does not offer is refused")
        chat = (await new_chat()).json()
        check(chat["permission_modes"] == ["default", "acceptEdits", "auto"], "no permission-skipping modes offered")

        async def events(cid):
            path = TMP / "runner/chats" / cid / "events.jsonl"
            return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

        async def texts(cid):
            return "\n".join(str(e.get("text", "")) for e in await events(cid) if e["type"] in ("text", "error", *(["user"] if DESKTOP else [])))

        async def has(cid, what):
            return what in await texts(cid)

        async def say(cid, text, wait="idle", **extra):
            res = await http.post(f"/api/agent-chats/{cid}/messages", json={"text": text, **extra})
            assert res.status_code == 202, res.text
            if wait:
                async def done():
                    return (await http.get(f"/api/agent-chats/{cid}")).json()["status"] in (wait, "error")
                await until(done, f"turn ends ({text})", 90)
                status = (await http.get(f"/api/agent-chats/{cid}")).json()["status"]
                check(status == wait, f"turn {text!r} -> {status}")
            return await texts(cid)

        if DESKTOP:
            org = HOME / "Roaming/Claude/claude-code-sessions/acc/org"
            org.mkdir(parents=True)

            def record(n: int, folder, **extra) -> str:
                session = f"00000000-0000-4000-8000-{n:012d}"
                (org / f"local_{n}.json").write_text(json.dumps({"sessionId": f"local_{n}", "cliSessionId": session, "cwd": str(folder), "title": f"Desktop {n}",
                                                                 "isArchived": False, "permissionMode": "auto", "lastActivityAt": time.time() * 1000, **extra}))
                return session

            async def listed(title):
                return next((c for c in (await http.get("/api/agent-chats")).json() if c["title"] == title), None)

            async def lines(cid):
                return [(e["type"], e["text"]) for e in await events(cid) if e["type"] in ("user", "text", "error")]

            one = record(1, TMP / "work")
            remember(HOME, one, "user", "hello <system-reminder>secret</system-reminder>")
            remember(HOME, one, "assistant", "sidechain", isSidechain=True)
            remember(HOME, one, "assistant", "hi there")
            remember(HOME, record(2, TMP / "work", isArchived=True), "user", "old")
            remember(HOME, record(3, TMP), "user", "not allowed")
            c1 = await until(lambda: listed("Desktop 1"), "a Desktop chat comes to the page")
            await until(lambda: has(c1["id"], "hi there"), "with its messages")
            check(await lines(c1["id"]) == [("user", "hello"), ("text", "hi there")] and c1["permission_mode"] == "auto", "a Desktop chat is on the page with its messages")
            check(not await listed("Desktop 2") and not await listed("Desktop 3"), "archived and not allowed ones are not")
            check((await connected())["desktop_hidden"] == 1, "the page can say that some are missing, without their folders")

            (TMP / "third").mkdir()
            environment("Game", TMP / "second", TMP / "third")

            async def changed():
                return (await connected())["projects"] == [{"name": "Game", "folders": [str(TMP / f) for f in ("work", "second", "third")]}]
            await until(changed, "an environment changed in Desktop is changed on the page", 10)

            remember(HOME, one, "user", "more in Desktop")
            await until(lambda: has(c1["id"], "more in Desktop"), "what is added in Desktop follows")

            # Desktop's own process on the chat: a stand-in called claude
            sleeper = TMP / "bin/claude"
            sleeper.parent.mkdir()
            shutil.copy(shutil.which("sleep"), sleeper)
            other = subprocess.Popen([sleeper, "300"])
            holder = subprocess.Popen([sleeper, "300"])
            notes = HOME / ".claude/sessions"
            notes.mkdir()

            def note(p, session, status, entry="claude-desktop", at=None):
                (notes / f"{p.pid}.json").write_text(json.dumps({"pid": p.pid, "sessionId": session, "status": status, "entrypoint": entry, "startedAt": (at or time.time()) * 1000}))
            note(other, "another", "idle")
            note(holder, one, "busy")
            t = await say(c1["id"], "while busy", wait="error")
            check("is working in this chat right now" in t and holder.poll() is None, "a chat Desktop works in is left alone")
            note(holder, one, "idle", at=time.time() - 9999)
            await say(c1["id"], "with a stale note")
            check(holder.poll() is None, "a process that is not the noted one is never ended")
            note(holder, one, "idle", entry="cli")
            t = await say(c1["id"], "with a terminal", wait="error")
            check("open in a terminal" in t, "a chat open in a terminal is left alone")
            note(holder, one, "idle")
            remember(HOME, one, "user", "said in Desktop just before")
            t = await say(c1["id"], "from the page")
            await say(c1["id"], "and again")

            async def warnings():
                return sum(e["type"] == "desktop_stale" for e in await events(c1["id"]))
            check(holder.poll() is None and await warnings() == 1, "Desktop's idle process is not ended, the person is warned once")
            other.kill()
            holder.kill()
            holder.wait()
            check("resumed=True" in t and "answer to from the page" in t, "the page goes on with the same session")
            await asyncio.sleep(4)
            said = [x for _, x in await lines(c1["id"])]
            check(all(said.count(x) == 1 for x in ("said in Desktop just before", "from the page", "answer to from the page", "with a stale note")), f"nothing is shown twice or lost {said}")

            c4 = (await new_chat()).json()
            await say(c4["id"], "born on the page")
            links = TMP / "links"

            async def offered():
                return links.is_file() and links.read_text().split()
            check(await until(offered, "a page chat is offered to Desktop") == [f"claude://resume?session={c4['session_id']}"], "a chat made on the page goes to Desktop")
            await asyncio.sleep(3)
            check(len(links.read_text().split()) == 1, "once")
            (org / "local_4.json").write_text(json.dumps({"sessionId": "local_4", "cliSessionId": c4["session_id"], "cwd": str(TMP / "work"), "title": "x", "isArchived": False, "lastActivityAt": 1}))
            await asyncio.sleep(3)
            remember(HOME, c4["session_id"], "user", "went on in Desktop")
            await until(lambda: has(c4["id"], "went on in Desktop"), "and what is said there comes back")
            check([x for _, x in await lines(c4["id"])].count("born on the page") == 1, "the page's own turn is not repeated")

            record(1, TMP / "work", isArchived=True)

            async def put_away():
                return (await http.get(f"/api/agent-chats/{c1['id']}")).json().get("done")
            await until(put_away, "archived in Desktop = done here")
            record(1, TMP / "work")

            async def back():
                return not await put_away()
            await until(back, "and back")
            await http.delete(f"/api/agent-chats/{c1['id']}")
            await asyncio.sleep(3)
            check(not await listed("Desktop 1"), "a chat deleted on the page does not come back")
            check("Could not compare" not in (TMP / "companion.log").read_text(), "no errors on the PC")
            print("ALL OK")
            return

        if real:
            t = await say(chat["id"], "Create hello.txt containing exactly 'hi from pc', then send it to me with the send_file tool of the pc server. "
                          "Then call the orchestrator list_projects tool. Reply in one short line.", wait=None)

            async def settled():
                st = (await http.get(f"/api/agent-chats/{chat['id']}")).json()["status"]
                for e in await events(chat["id"]):
                    if e["type"] == "permission_request":
                        await http.post(f"/api/agent-chats/{chat['id']}/permissions/{e['request_id']}", json={"decision": "allow"})
                return st in ("idle", "error")
            await until(settled, "the real claude finishes", 180)
            for e in await events(chat["id"]):
                print("    ", json.dumps(e, ensure_ascii=False)[:260])
            check((TMP / "work/hello.txt").is_file() and any(e["type"] == "media" for e in await events(chat["id"])), "real claude: file written and shown in the chat")
            t = await say(chat["id"], "What did you name the file? One word.")
            check("hello" in t.splitlines()[-1].lower(), "real claude: remembers the chat")
            return

        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 100).decode()
        t = await say(chat["id"], "[file]", images=[{"media_type": "image/png", "data": png}],
                      files=[{"name": "бриф: v1.txt", "data": base64.b64encode("привіт".encode()).decode()}])
        check(f"cwd={TMP}/work pictures=1 resumed=False" in t and "file says привіт" in t, "a picture and a file reach the PC")
        check((await http.patch(f"/api/agent-chats/{chat['id']}", json={"permission_mode": "bypassPermissions"})).status_code == 400, "no mode without any check")
        check((await http.patch(f"/api/agent-chats/{chat['id']}", json={"permission_mode": "auto"})).status_code == 200, "auto can be chosen")
        t = await say(chat["id"], "[dirs]")
        check(f"{TMP}/second md=1" in t, "all folders of the project are Claude's")
        t = await say(chat["id"], "[send]")
        check("mode=auto" in t, "auto reaches claude on the PC")
        check("resumed=True" in t, "the next message continues the session")
        check("outside the folders allowed" in t, "a file outside the folders is not sent")
        media = [e for e in await events(chat["id"]) if e["type"] == "media"]
        check(len(media) == 1 and media[0]["name"] == "shot.txt", "a file from the PC is shown in the chat")
        t = await say(chat["id"], f"[get]{media[0]['asset_id']} now")
        saved = list((TMP / "pcdata/inbox" / chat["id"]).glob("*.txt"))
        check("Saved to" in t and saved and saved[0].read_text() == "from the pc", "an asset reaches the PC")

        await say(chat["id"], "[ask]", wait="awaiting_approval")
        check([e["description"] for e in await events(chat["id"]) if e["type"] == "permission_request"] == ["Збирає плагін"], "the card has the agent's own words")
        await http.post(f"/api/agent-chats/{chat['id']}/permissions/q1", json={"decision": "deny"})

        await until(lambda: has(chat["id"], "answer deny"), "Deny reaches the PC")

        async def status(cid, want):
            return (await http.get(f"/api/agent-chats/{cid}")).json()["status"] == want
        await until(lambda: status(chat["id"], "idle"), "idle again")

        await say(chat["id"], "[listen]", wait=None)
        await asyncio.sleep(2)
        await http.post(f"/api/agent-chats/{chat['id']}/messages", json={"text": "and one more thing"})
        await until(lambda: has(chat["id"], "heard and one more thing"), "a message reaches the turn in flight")
        await until(lambda: status(chat["id"], "idle"), "idle again")
        check(True, "Deny, and a message in the middle of a turn")

        await say(chat["id"], "[hang]", wait=None)
        await asyncio.sleep(2)
        await http.post(f"/api/agent-chats/{chat['id']}/stop")
        await until(lambda: status(chat["id"], "stopped"), "Stop works")
        left = subprocess.run(["pgrep", "-f", str(TMP / "pcdata/run")], capture_output=True, text=True).stdout.split()
        check(not left, "Stop ends the process on the PC")

        await say(chat["id"], "[slow]", wait=None)
        await asyncio.sleep(2)
        kill("api")
        await asyncio.sleep(1)
        start_api()
        await until(api_up, "the orchestrator is back")
        await until(lambda: status(chat["id"], "idle"), "the turn survives a restart", 60)
        ticks = [x for x in (await texts(chat["id"])).splitlines() if x.startswith("tick")]
        check(ticks == [f"tick {i}" for i in range(8)], "an orchestrator restart loses and repeats nothing")
        pc = await until(connected, "the companion reconnects")

        async def restart_runner(hard):
            """hard: as the page's restart button and a crash do it, with no goodbye."""
            if hard:
                os.killpg(procs["runner"].pid, signal.SIGKILL)
                procs.pop("runner").wait()
            else:
                kill("runner")
            await asyncio.sleep(2)
            start_runner()
            await until(api_up, "the runner is back")

        for hard in (False, True):
            how = "a killed runner" if hard else "a runner restart"
            before = len(await events(chat["id"]))
            await say(chat["id"], "[slow]", wait=None)
            await asyncio.sleep(3)
            await restart_runner(hard)
            check(await status(chat["id"], "running"), f"{how}: the turn is still running")
            await until(lambda: status(chat["id"], "idle"), f"{how}: the turn ends normally", 60)
            new = (await events(chat["id"]))[before:]
            ticks = [e["text"] for e in new if e["type"] == "text" and e["text"].startswith("tick")]
            check(ticks == [f"tick {i}" for i in range(8)] and not any(e["type"] == "error" for e in new), f"{how} loses and repeats nothing {ticks}")

            before = len(await events(chat["id"]))
            await say(chat["id"], "[ask]", wait="awaiting_approval")
            await restart_runner(hard)
            check(await status(chat["id"], "awaiting_approval"), f"{how}: the question still waits")
            res = await http.post(f"/api/agent-chats/{chat['id']}/permissions/q1", json={"decision": "allow"})
            check(res.status_code < 300, f"{how}: it can be answered {res.text}")
            await until(lambda: status(chat["id"], "idle"), f"{how}: the answered turn ends")
            new = (await events(chat["id"]))[before:]
            check(sum(e["type"] == "permission_request" for e in new) == 1 and any(e.get("text") == "answer allow" for e in new), f"{how}: one card, the answer reaches the PC")

        await say(chat["id"], "[hang]", wait=None)
        await asyncio.sleep(2)
        await restart_runner(True)
        await http.post(f"/api/agent-chats/{chat['id']}/stop")
        await until(lambda: status(chat["id"], "stopped"), "Stop works after a runner restart")
        check(not list(TMP.glob("runner/chats/*/pc_run.jsonl")), "Stop works after a runner restart, no journal left behind")

        await say(chat["id"], "[hang]", wait=None)
        await asyncio.sleep(2)
        os.killpg(procs["companion"].pid, signal.SIGKILL)
        procs.pop("companion").wait()
        start_companion(str(fake))
        await until(lambda: has(chat["id"], "was restarted during the turn"), "a dead companion's turn ends with a reason", 60)
        check(True, "the companion restarting ends its turn and says why")
        pc = await until(connected, "the companion reconnects")

        # Another version here than on the PC (its files are the ones changed; the server serves the real ones).
        mine, served = TMP / "OrchestratorPC", zipfile.ZipFile(z)
        real_code = served.read("OrchestratorPC/companion.py")
        (mine / "companion.py").write_bytes(real_code.replace(b'VERSION = "', b'VERSION = "old-'))
        (mine / "win_capture.py").unlink()

        async def version(old: bool):
            c = await connected()
            return c and c["version"].startswith("old-") == old and c
        kill("companion")
        start_companion(str(fake))
        pc = await until(lambda: version(False), "the companion updates itself")
        await asyncio.sleep(1)
        check((mine / "companion.py").read_bytes() == real_code and (mine / "win_capture.py").is_file()
              and "starting again" in (TMP / "companion.log").read_text(), "an older companion updates itself and reconnects")
        await say(chat["id"], "[slow]", wait=None)
        await asyncio.sleep(2)
        (mine / "README.txt").write_text("old")
        kill("api")
        start_api()
        await until(api_up, "the orchestrator is back")
        await until(connected, "the companion reconnects")
        check((mine / "README.txt").read_text() == "old", "no update in the middle of a turn")
        await until(lambda: status(chat["id"], "idle"), "the turn ends", 60)

        async def updated():
            return (mine / "README.txt").read_text() != "old"
        await until(updated, "the update comes after the turn")
        check(True, "the update waits for the turn to end")
        await asyncio.sleep(1)
        pc = await until(connected, "the companion reconnects")

        # A code task, from a dev chat here.
        root = TMP / "repo/plugin"
        (root / "sub").mkdir(parents=True)
        for name in ("a.txt", "b.txt", "gone.txt", "sub/c.txt"):
            (root / name).write_text(name)
        dev = (await http.post("/api/agent-chats", json={"kind": "dev", "model": "sonnet", "effort": "low"})).json()
        (TMP / "brief.md").write_text("[task] fix a")
        run = await asyncio.to_thread(subprocess.run, [sys.executable, REPO / "scripts/pc_task.py", "--dir", root, "--brief", TMP / "brief.md"], capture_output=True, text=True,
                             env={**os.environ, "ORCH_API_URL": BASE, "ORCH_API_TOKEN": TOKEN, "ORCH_CHAT_ID": dev["id"]})
        check(run.returncode == 0, "pc_task.py gives a task " + run.stderr)
        task_id = run.stdout.split("PC chat ")[1].split()[0]
        check((await http.get(f"/api/agent-chats/{task_id}")).json()["permission_mode"] == "auto", "a task follows the mode used on the PC")
        task = (await http.get(f"/api/agent-chats/{task_id}")).json()
        check((task["requested_model"], task["effort"]) == ("sonnet", "low"), "a task without a model takes the asking chat's settings")
        (root / "a.txt").write_text("changed here too")

        async def returned():
            return next((e["text"] for e in await events(dev["id"]) if e["type"] == "user"), None)
        message = await until(returned, "the result comes to the chat that asked", 60)
        check("- changed: a.txt" in message and "- new: sub/new.txt" in message and "- deleted: gone.txt" in message
              and "Binaries" not in message and "by hand: a.txt" in message, "changed files come back, the conflict is named")
        result = TMP / "runner/chats" / task_id / "results/1"
        check((result / "a.txt").read_text() == "fixed" and (root / "a.txt").read_text() == "changed here too", "nothing here is overwritten")
        check((await http.get(f"/api/agent-chats/{task_id}")).json()["pc_task"] == {"from_chat": dev["id"], "name": "plugin", "returned": 1}, "the page sees a short task note only")

        # Another device's key must not open this PC's chats.
        ask = (await http.post("/api/bridge/device/pair", json={"app": "pc", "name": "OTHER"})).json()
        await http.post(f"/api/bridge/pairing/{ask['request_id']}/approve")
        key = (await http.post(f"/api/bridge/device/pair/{ask['request_id']}/poll", json={"secret": ask["secret"]})).json()["key"]
        other = {"Authorization": f"Bearer {key}"}
        codes = [(await http.get(f"/api/bridge/device/agent/chats/{task_id}/task", headers=other)).status_code,
                 (await http.get(f"/api/bridge/device/agent/chats/{chat['id']}/assets/{media[0]['asset_id']}", headers=other)).status_code,
                 (await http.get("/api/agent-chats", headers=other)).status_code]
        check(codes == [404, 404, 401], f"another PC's key opens nothing here {codes}")
        ask = (await http.post("/api/bridge/device/pair", json={"app": "blender", "name": "B"})).json()
        await http.post(f"/api/bridge/pairing/{ask['request_id']}/approve")
        key = (await http.post(f"/api/bridge/device/pair/{ask['request_id']}/poll", json={"secret": ask["secret"]})).json()["key"]
        check((await http.get("/api/bridge/device/agent/runs", headers={"Authorization": f"Bearer {key}"})).status_code == 403, "a Blender key runs no agents")

        kill("companion")
        await asyncio.sleep(1)
        t = await say(chat["id"], "anyone?", wait="error")
        check("is not connected" in t, "a PC that is off is said so at once")
    print("ALL OK")


try:
    asyncio.run(main())
finally:
    for n in list(procs):
        kill(n)
    shutil.rmtree(TMP, ignore_errors=True)
