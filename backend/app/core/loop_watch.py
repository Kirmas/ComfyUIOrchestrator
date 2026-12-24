"""Names the code that blocks the event loop.

Everything here shares one event loop, so any long synchronous call freezes
the whole site. This writes to the log (Logs page) where the loop is stuck,
WHILE it is stuck: a separate thread looks at the loop thread's stack when the
loop hasn't ticked for STUCK_S.
"""
import asyncio
import logging
import sys
import threading
import time
import traceback

logger = logging.getLogger(__name__)
TICK_S = 0.25
STUCK_S = 1.0


async def loop_watch() -> None:
    loop_thread = threading.get_ident()
    last = time.monotonic()
    stop = threading.Event()

    def watch() -> None:
        reported = None  # the tick already reported: one line per freeze
        while not stop.wait(TICK_S):
            tick = last
            if time.monotonic() - tick < STUCK_S or tick == reported:
                continue
            reported = tick
            frame = sys._current_frames().get(loop_thread)
            stack = "".join(traceback.format_stack(frame)[-8:]) if frame else "(no stack)"
            logger.warning("event loop blocked for over %.1f s, now in:\n%s", STUCK_S, stack)

    threading.Thread(target=watch, name="loop-watch", daemon=True).start()
    try:
        while True:
            await asyncio.sleep(TICK_S)
            now = time.monotonic()
            if now - last > STUCK_S + TICK_S:
                logger.warning("event loop was blocked for %.1f s", now - last)
            last = now
    finally:
        stop.set()
