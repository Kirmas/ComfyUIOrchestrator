"""Sign a CLI in again from the page, without SSH.

The CLI still does the whole OAuth exchange and stores its own token; this only
runs its headless login command, hands the page the link it prints (and Codex's
one-time code), and writes back the code the person pasted. What differs per
CLI lives on its `Provider` class (login_args, login_env, login_credential,
login_status).

`codex login` deletes the current login the moment it STARTS (checked with a
dummy auth.json), so a cancelled or timed-out attempt would sign the person
out. A provider with a `login_credential` therefore signs in inside a throwaway
home, and only a successful token file replaces the real one.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import time
from typing import Callable

from providers import DATA_DIR

LOGIN_TIMEOUT = 15 * 60  # Codex's one-time code lives exactly this long
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)")
# Only once the line is complete: a chunk may end in the middle of the link.
URL_RE = re.compile(r"(https://\S+)\s")
DEVICE_CODE_RE = re.compile(r"\b[A-Z0-9]{4,}-[A-Z0-9]{4,}\b")

_sessions: dict[str, "LoginSession"] = {}


class LoginSession:
    def __init__(self, provider, on_success: Callable):
        self.provider = provider
        self.on_success = on_success
        self.state = "running"  # running | done | failed
        self.url: str | None = None
        self.device_code: str | None = None
        self.code_sent = False
        self.output = ""
        self.started_at = time.time()
        self.proc: asyncio.subprocess.Process | None = None
        self.task: asyncio.Task | None = None
        self.staging = DATA_DIR / "login" / provider.id

    async def start(self) -> None:
        shutil.rmtree(self.staging, ignore_errors=True)
        self.staging.mkdir(parents=True, mode=0o700)
        self.proc = await asyncio.create_subprocess_exec(
            self.provider.binary, *self.provider.login_args,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "BROWSER": "/bin/false", **self.provider.login_env(self.staging)},
            start_new_session=True,
        )
        self.task = asyncio.create_task(self._watch())

    async def _watch(self) -> None:
        try:
            await asyncio.wait_for(self._read(), LOGIN_TIMEOUT)
            ok = await self.proc.wait() == 0
            if ok:
                self._install()
        except asyncio.TimeoutError:
            ok = False
            self.output += "\nTimed out."
        except OSError as exc:
            ok = False
            self.output += f"\n{exc}"
        finally:
            self._kill()
            shutil.rmtree(self.staging, ignore_errors=True)
        self.state = "done" if ok else "failed"
        if ok:
            await self.on_success(self.provider)

    async def _read(self) -> None:
        # Chunks, not lines: "Paste code here >" never ends in a newline.
        while chunk := await self.proc.stdout.read(4096):
            self.output = (self.output + ANSI_RE.sub("", chunk.decode(errors="replace")))[-4000:]
            if not self.url and (m := URL_RE.search(self.output)):
                self.url = m.group(1)
            if not self.provider.login_takes_code and not self.device_code and (m := DEVICE_CODE_RE.search(self.output)):
                self.device_code = m.group(0)

    def _install(self) -> None:
        """Move a staged token over the real one."""
        paths = self.provider.login_credential(self.staging)
        if not paths:
            return
        staged, real = paths
        if not staged.is_file():
            self.output += "\nThe CLI finished but wrote no token; the old login is unchanged."
            raise OSError("no token written")
        real.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(staged, real)

    async def send_code(self, code: str) -> None:
        self.proc.stdin.write(code.encode() + b"\n")
        await self.proc.stdin.drain()
        self.code_sent = True

    def _kill(self) -> None:
        if self.proc and self.proc.returncode is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    async def cancel(self) -> None:
        self._kill()
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    def public(self) -> dict:
        return {
            "state": self.state,
            "url": self.url,
            "device_code": self.device_code,
            "takes_code": self.provider.login_takes_code,
            "code_sent": self.code_sent,
            "expires_at": self.started_at + LOGIN_TIMEOUT,
            "output": self.output[-800:] if self.state == "failed" else "",
        }


async def status(provider) -> dict:
    session = _sessions.get(provider.id)
    try:
        account = await provider.login_status()
    except (OSError, asyncio.TimeoutError, ValueError):
        account = {"logged_in": None}
    return {"provider": provider.id, **account, "session": session.public() if session else None}


async def start(provider, on_success: Callable) -> None:
    await cancel(provider.id)  # "again" throws the previous attempt away
    session = LoginSession(provider, on_success)
    await session.start()
    _sessions[provider.id] = session
    # Give the CLI a moment so the first answer already carries the link.
    for _ in range(50):
        if session.url and (provider.login_takes_code or session.device_code):
            break
        if session.state != "running":
            break
        await asyncio.sleep(0.1)


async def send_code(provider_id: str, code: str) -> None:
    session = _sessions.get(provider_id)
    if not session or session.state != "running" or not session.provider.login_takes_code:
        raise RuntimeError("No sign-in is waiting for a code; start it again")
    await session.send_code(code)


async def cancel(provider_id: str) -> None:
    if session := _sessions.pop(provider_id, None):
        await session.cancel()
