"""Single-account Studio OAuth. The browser only handles the one-use PKCE callback."""
from contextlib import asynccontextmanager

import asyncio
import base64
import hashlib
import json
import os
import secrets
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from app.config import BASE_DIR

router = APIRouter(prefix="/api/tripo", tags=["tripo"])
ISSUER = "https://oauth.tripo3d.ai/oauth2"
RESOURCE = "https://msapi.tripo3d.ai/mcp"
CALLBACK = "http://127.0.0.1:39471/tripo/callback"
SCOPE = "offline_access asset:read asset:download asset:upload asset:create asset:edit task:read task:cancel"
STORE = BASE_DIR / ".tripo-oauth.json"
lock = asyncio.Lock()
# State and verifier are deliberately short-lived and lost on restart.
pending: dict[str, tuple[float, str]] = {}


def load(store=None) -> dict:
    try:
        return json.loads((store or STORE).read_text())
    except FileNotFoundError:
        return {}


def save(record: dict, store=None) -> None:
    store = store or STORE
    with tempfile.NamedTemporaryFile(mode="w", dir=store.parent, delete=False) as out:
        path = Path(out.name)
        try:
            json.dump(record, out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(path, store)
        finally:
            path.unlink(missing_ok=True)


async def post(endpoint: str, **kwargs) -> dict:
    try:
        async with httpx.AsyncClient(timeout=20, headers={"User-Agent": "ComfyUI-Orchestrator/1.0"}) as client:
            response = await client.post(f"{ISSUER}/{endpoint}", **kwargs)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        # Provider responses may contain credentials. Never forward the body.
        raise HTTPException(502, f"Tripo OAuth request failed ({endpoint})") from exc


def prune() -> None:
    for state, (until, _) in list(pending.items()):
        if until <= time.monotonic():
            del pending[state]


@router.get("/status")
async def status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    prune()
    record = load()
    return {"connected": bool(record.get("refresh_token") or record.get("expires_at", 0) > time.time()),
            "pending": bool(pending)}


@router.post("/start")
async def start(response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with lock:
        record = load()
        # A previous read-only registration cannot authorize the expanded scopes.
        # Keep the working token paired with its own client until consent succeeds.
        client_id = record.get("registration_client_id")
        if not client_id:
            client = await post("register", json={
                "client_name": "ComfyUI Orchestrator", "redirect_uris": [CALLBACK],
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                "token_endpoint_auth_method": "none", "scope": SCOPE,
            })
            client_id = client["client_id"]
            record["registration_client_id"] = client_id
            save(record)
        prune()
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        pending[state] = (time.monotonic() + 600, verifier)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        params = {"client_id": client_id, "redirect_uri": CALLBACK, "response_type": "code",
                  "state": state, "scope": SCOPE, "code_challenge": challenge,
                  "code_challenge_method": "S256", "resource": RESOURCE}
        return {"url": f"{ISSUER}/auth?{urlencode(params)}"}


class Callback(BaseModel):
    url: str = Field(min_length=1, max_length=8192)


@router.post("/finish", status_code=204)
async def finish(body: Callback):
    url = body.url.strip()
    if not url.startswith(CALLBACK + "?"):
        raise HTTPException(400, "Expected the full Tripo loopback callback URL")
    params = parse_qs(urlsplit(url).query)
    states = params.get("state", [])
    state = states[0] if len(states) == 1 else ""
    async with lock:
        prune()
        attempt = pending.pop(state, None)
        if not attempt:
            raise HTTPException(400, "Login expired or unknown. Start a new connection.")
        if "error" in params or len(params.get("code", [])) != 1:
            raise HTTPException(400, "Tripo authorization was not completed")
        record = load()
        tokens = await post("token", data={
            "grant_type": "authorization_code", "client_id": record["registration_client_id"],
            "redirect_uri": CALLBACK, "code": params["code"][0], "code_verifier": attempt[1],
            "resource": RESOURCE,
        })
        if not tokens.get("access_token") or tokens.get("token_type", "").lower() != "bearer":
            raise HTTPException(502, "Invalid Tripo token response")
        save({"client_id": record["registration_client_id"],
              "registration_client_id": record["registration_client_id"], "access_token": tokens["access_token"],
              "refresh_token": tokens.get("refresh_token"), "scope": tokens.get("scope", SCOPE),
              "expires_at": time.time() + int(tokens.get("expires_in", 0))})
        pending.clear()
    return Response(status_code=204)


@router.delete("", status_code=204)
async def disconnect():
    async with lock:
        pending.clear()
        STORE.unlink(missing_ok=True)
    return Response(status_code=204)


@asynccontextmanager
async def studio_session():
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with lock:
        record = load()
        if not record.get("access_token"):
            raise HTTPException(409, "Connect Tripo Studio first")
        if record["expires_at"] <= time.time() + 30:
            if not record.get("refresh_token"):
                raise HTTPException(409, "Reconnect Tripo Studio")
            fresh = await post("token", data={"grant_type": "refresh_token",
                               "refresh_token": record["refresh_token"], "client_id": record["client_id"]})
            record.update(access_token=fresh["access_token"], expires_at=time.time() + int(fresh["expires_in"]),
                          refresh_token=fresh.get("refresh_token") or record["refresh_token"])
            save(record)
        token = record["access_token"]
    try:
        # httpx gives up after 5 s by default; Studio often takes longer to answer.
        async with asyncio.timeout(30), httpx.AsyncClient(timeout=30, headers={"Authorization": f"Bearer {token}"}) as client:
            async with streamable_http_client(RESOURCE, http_client=client) as (reader, writer, _):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    yield session
    except Exception:
        raise HTTPException(502, "Tripo Studio request failed") from None


@router.get("/verify")
async def verify(tool_name: str | None = None):
    async with studio_session() as session:
        page = await session.list_tools()
        tools = list(page.tools)
        while page.nextCursor:
            page = await session.list_tools(cursor=page.nextCursor)
            tools.extend(page.tools)
        if tool_name is None:
            return {"tools": [tool.name for tool in tools]}
        for tool in tools:
            if tool.name == tool_name:
                return {"description": tool.description, "schema": tool.inputSchema}
    raise HTTPException(404, "Unknown Tripo tool")


@router.get("/models")
async def list_models():
    async with studio_session() as session:
        result = await session.call_tool("tripo_list_model_assets", {})
    if result.isError:
        raise HTTPException(502, "Tripo could not list model assets")
    if result.structuredContent is not None:
        return result.structuredContent
    return json.loads(result.content[0].text)


class Estimate(BaseModel):
    operation: str
    params: dict


@router.post("/estimate")
async def estimate(body: Estimate):
    from app.core import tripo_jobs, tripo_nodes
    from app.core import tripo_account
    try:
        tool = tripo_nodes.provider_tool(body.operation)
        args = tripo_nodes.arguments(body.operation, body.params, False)
        plan = await tripo_account.current_plan()
        problem = tripo_nodes.plan_error(tool, args, plan) or (
            tripo_nodes.plan_error(body.operation, args, plan) if body.operation in tripo_nodes.OP_MIN_PLAN else None)
        if problem:
            raise ValueError(problem)
        return {"credits": tripo_jobs.cost(tool, args)}
    except (ValueError, KeyError) as exc:
        raise HTTPException(422, str(exc)) from exc


class StudioRun(BaseModel):
    credits: int = Field(ge=0)
    intent: str = Field(min_length=1, max_length=128)


from uuid import UUID


@router.post("/workflows/{node_id}/run")
async def run_workflow(node_id: UUID, body: StudioRun):
    from app.core.tripo_jobs import start_workflow
    try:
        return await start_workflow(node_id, "000000000000", body.intent, confirmation=body.credits)
    except (ValueError, KeyError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/workflows/{node_id}/file")
async def undelivered_file(node_id: UUID):
    """Whether a stopped run has a finished file in Studio. Doesn't ask Studio."""
    from app.core.tripo_jobs import undelivered
    from app.db.base import async_session_maker
    async with async_session_maker() as db:
        jobs = await undelivered(db, node_id)
        # node_id: the result cell a hand-downloaded file is uploaded into.
        return {"node_id": str(jobs[0].node_id) if jobs else None}


@router.post("/workflows/{node_id}/file/links")
async def undelivered_file_links(node_id: UUID, response: Response):
    from app.core.tripo_jobs import file_links, undelivered
    from app.db.base import async_session_maker
    response.headers["Cache-Control"] = "no-store"
    async with async_session_maker() as db:
        jobs = await undelivered(db, node_id)
        if not jobs:
            raise HTTPException(409, "No finished Tripo file is waiting for this cell")
        try:
            return await file_links(jobs)
        except (ValueError, KeyError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(502, "Tripo gave no download link") from exc


@router.post("/workflows/{node_id}/file/retry", status_code=204)
async def retry_file(node_id: UUID):
    from app.core.tripo_jobs import execution_lock, restart_download, undelivered
    from app.db.base import async_session_maker
    async with execution_lock, async_session_maker() as db:
        jobs = await undelivered(db, node_id)
        if not jobs:
            raise HTTPException(409, "No finished Tripo file is waiting for this cell")
        await restart_download(db, jobs[0])
    return Response(status_code=204)


from app.core.tripo_account import Plan


@router.get("/account")
async def account_estimate():
    from app.core.tripo_account import status
    return await status()


@router.put("/account")
async def update_account(body: Plan):
    from app.core.tripo_account import configure, status
    configure(body)
    return await status()


class ModelLink(BaseModel):
    model_id: UUID


@router.put("/assets/{asset_id}/model-link")
async def link_existing_model(asset_id: UUID, body: ModelLink):
    """Associate a known historical Studio model with a mesh saved before ID tracking."""
    from app.core.tripo_jobs import call
    from app.db.base import async_session_maker
    from app.db.models import Asset, AssetKind

    rid = str(body.model_id)
    remote = await call("get_model_asset", {"model_id": rid})
    if remote.get("model", remote).get("model_id") != rid:
        raise HTTPException(409, "Studio did not confirm this model ID")
    async with async_session_maker() as db:
        asset = await db.get(Asset, asset_id, with_for_update=True)
        if asset is None or asset.kind != AssetKind.mesh:
            raise HTTPException(404, "Local mesh not found")
        meta = dict(asset.meta or {})
        if meta.get("tripo_id") not in (None, rid) or meta.get("tripo_import"):
            raise HTTPException(409, "Mesh already has a different Studio link or pending import")
        asset.meta = {**meta, "tripo_id": rid}
        await db.commit()
    return {"asset_id": str(asset_id), "model_id": rid}
