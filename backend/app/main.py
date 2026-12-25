import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import Scope

from app.api.routes import agent_chats, agent_skills, agent_tasks, annotations, assets, backends, boards, bridge, capabilities, dashboards, design_docs, google, health, jobs, logs, node_templates, node_types, nodes, project_categories, projects, push, scenes, storage, system, tracks, tripo, ws
from app.config import get_settings
from app.core.auth import auth_middleware
from app.core.blender_scene import scene_manager, scene_sweeper_loop
from app.core import cloud_backup
from app.core.comfy_log import comfy_log_loop
from app.core.heartbeat import heartbeat_loop
from app.core.logging_setup import configure_logging
from app.core.loop_watch import loop_watch
from app.core.proxmox_power import power_manager
from app.core.queue import job_queue
from app.mcp import tools  # noqa: F401 -- importing registers the MCP tools
from app.mcp.client import set_app
from app.mcp.server import mcp_server
from app.core.google_batch import worker as google_batch_worker
from app.core.tripo_jobs import worker as tripo_worker
from app.worker.tasks import recover_orphaned_jobs


class FrontendStaticFiles(StaticFiles):
    """Vite fingerprints every JS/CSS file by content
    (`assets/index-<hash>.js`), so those are safe to cache forever -- but
    `index.html` is what names those hashed files, and plain `StaticFiles`
    sends no Cache-Control at all, only Last-Modified/ETag. A browser that
    already has a tab/history for this origin can serve that response
    straight from its heuristic cache without revalidating, so a deploy can
    leave a browser on the *previous* index.html pointing at a bundle that
    no longer exists on disk -- our own code looks unchanged there until a
    hard refresh, even though the server has the fix (2026-08-09, the
    Compare select/discard buttons appeared to be missing on desktop only
    because that tab's index.html predated the deploy). `html=True` also
    serves index.html for any unmatched path (SPA fallback) and 404.html for
    real misses, so both get the same no-cache treatment; everything else
    (the hashed assets) gets a long, immutable max-age instead."""

    def file_response(self, full_path, stat_result, scope: Scope, status_code: int = 200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        if os.path.basename(str(full_path)) in ("index.html", "404.html"):
            response.headers["Cache-Control"] = "no-cache"
        else:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    # recover_orphaned_jobs must finish before anything can be asked for job
    # status: an agent polling await_node would otherwise read a stale
    # "running" job that no backend is actually working on and never learn to
    # re-roll it (roadmap.md, "handle persistence").
    await recover_orphaned_jobs()
    await job_queue.start()
    from app.core.tripo_account import watch
    studio_watch = asyncio.create_task(watch())
    delivery_task = asyncio.create_task(tripo_worker())
    batch_task = asyncio.create_task(google_batch_worker())
    heartbeat_task = asyncio.create_task(heartbeat_loop())
    loop_watch_task = asyncio.create_task(loop_watch())
    comfy_log_task = asyncio.create_task(comfy_log_loop())
    # Live Blender scenes: a restart leaves their directories but not their
    # processes, so mark them closed, then keep an eye on idle/memory/TTL.
    await scene_manager.recover()
    scene_task = asyncio.create_task(scene_sweeper_loop())
    power_task = asyncio.create_task(power_manager.monitor_loop())
    cloud_backup_task = asyncio.create_task(cloud_backup.scheduler_loop())
    # The MCP session manager owns the streamable-HTTP transport's own
    # background state; it has to be entered for /mcp to answer at all.
    async with mcp_server.session_manager.run():
        yield
    studio_watch.cancel()
    delivery_task.cancel()
    await asyncio.gather(studio_watch, delivery_task, return_exceptions=True)
    batch_task.cancel()
    heartbeat_task.cancel()
    loop_watch_task.cancel()
    comfy_log_task.cancel()
    scene_task.cancel()
    power_task.cancel()
    cloud_backup_task.cancel()
    await scene_manager.shutdown()
    await job_queue.stop()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging()
    app = FastAPI(title="ComfyUI Orchestrator", lifespan=lifespan)

    @app.exception_handler(Exception)
    async def _log_unhandled(request: Request, exc: Exception):
        # uvicorn's own traceback goes to stderr/journald, which the person
        # (and /api/logs) can't read -- so a bare "Internal Server Error" in
        # the browser was undiagnosable. Log it into the app log and name the
        # error in the response.
        logging.getLogger("app.http").exception("unhandled error in %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {exc}"[:500]})

    # Registration order matters: Starlette wraps the *last*-registered middleware
    # outermost, so auth must be registered before CORS -- otherwise a preflight
    # OPTIONS request (which never carries our Authorization header) gets a 401
    # from auth_middleware before CORSMiddleware ever runs, and the browser reports
    # that as a generic CORS failure instead of the real 401.
    app.middleware("http")(auth_middleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    for router in (
        health.router,
        backends.router,
        capabilities.router,
        node_templates.router,
        project_categories.router,
        projects.router,
        tracks.router,
        nodes.router,
        nodes.ticket_router,
        assets.router,
        jobs.router,
        logs.router,
        annotations.router,
        boards.router,
        design_docs.project_router,
        design_docs.router,
        node_types.router,
        dashboards.router,
        system.router,
        tripo.router,
        google.router,
        scenes.router,
        storage.router,
        agent_chats.router,
        agent_tasks.router,
        agent_skills.router,
        agent_chats.reports_router,
        agent_chats.night_router,
        push.router,
        bridge.router,
    ):
        app.include_router(router)

    app.include_router(ws.router)

    # streamable_http_app() must be called before lifespan touches
    # mcp_server.session_manager -- the manager is created lazily by this call
    # and raises if accessed first.
    app.mount("/mcp", mcp_server.streamable_http_app())

    # A Starlette Mount only matches paths *below* its prefix, so the exact
    # "/mcp" never reaches the mount above -- it falls through to the frontend's
    # catch-all StaticFiles mount, which answers POST with 405. Clients
    # overwhelmingly configure the URL without a trailing slash, so redirect it
    # (307 keeps the method and body intact).
    @app.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
    async def _mcp_no_trailing_slash():
        return RedirectResponse("/mcp/", status_code=307)

    set_app(app)

    if settings.frontend_dist_dir:
        dist = Path(settings.frontend_dist_dir)
        if dist.exists():
            app.mount("/", FrontendStaticFiles(directory=str(dist), html=True), name="frontend")

    return app


app = create_app()
