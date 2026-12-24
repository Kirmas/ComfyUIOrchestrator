"""Starting child processes from the API without `asyncio.create_subprocess_exec`.

The API runs on uvloop, which starts a child with a plain fork() and then runs
Python's after-fork cleanup in the copy. That cleanup frees thread-local
objects, and a native library may keep a thread pool in one (PyAV's
VideoReformatter does, after any video preview): the copy waits forever for
pool threads that only exist in the parent, the event loop waits for the copy,
and the whole site hangs (2026-12-24). `subprocess` goes through vfork and
execs straight away, with no Python code in between.
"""
import asyncio
import subprocess


class ChildProcess:
    """A long-lived child, with the part of asyncio's Process API we use."""

    def __init__(self, popen: subprocess.Popen):
        self._popen = popen
        self.pid = popen.pid

    @classmethod
    async def start(cls, argv: list[str], **kwargs) -> "ChildProcess":
        # Never pass preexec_fn: it brings the plain fork back.
        return cls(await asyncio.to_thread(subprocess.Popen, argv, stdin=subprocess.DEVNULL, **kwargs))

    @property
    def returncode(self) -> int | None:
        return self._popen.poll()

    def kill(self) -> None:
        self._popen.kill()

    async def wait(self) -> int:
        # Polled, not waited for in a thread: a thread would outlive a cancelled wait.
        while (code := self.returncode) is None:
            await asyncio.sleep(0.05)
        return code
