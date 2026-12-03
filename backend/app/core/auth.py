import hmac
import re

from fastapi import Request, WebSocket, status
from fastapi.responses import JSONResponse

from app.config import get_settings

PUBLIC_PATHS = {"/api/health"}
# The Unreal/Blender plugins never hold API_TOKEN: every route under this
# prefix checks a per-device key itself (routes/bridge.py `_device`), except
# the two pairing calls, which are how a device gets a key in the first place.
DEVICE_PREFIX = "/api/bridge/device/"
# Upload tickets (core/upload_tickets.py): the ticket in the URL is the credential.
TICKET_PREFIX = "/api/upload-ticket/"


async def auth_middleware(request: Request, call_next):
    settings = get_settings()
    path = request.url.path
    # /mcp is the MCP server (app/mcp/server.py). It must be behind the same
    # token as /api: the unit binds 0.0.0.0, so an unguarded /mcp would hand
    # any device on the LAN full node-creation and generation control.
    if not path.startswith("/api/") and not path.startswith("/ws/") and not path.startswith("/mcp"):
        return await call_next(request)
    if path in PUBLIC_PATHS or path.startswith(DEVICE_PREFIX) or path.startswith(TICKET_PREFIX):
        return await call_next(request)

    token = _extract_token(request.headers.get("authorization"), request.query_params.get("token"))
    if path.rstrip("/") == "/mcp" and token:
        scoped = re.fullmatch(r"(mcp-chat-v1\.([0-9a-f]{12}|[0-9a-fA-F-]{36}))\.([0-9a-f]{64})", token)
        if scoped and hmac.compare_digest(hmac.digest(settings.api_token.encode(), scoped[1].encode(), "sha256").hex(), scoped[3]):
            request.state.tripo_chat_id = scoped[2]
            return await call_next(request)
    if token != settings.api_token:
        # Raising HTTPException here would NOT be caught into a clean response --
        # Starlette's ExceptionMiddleware sits *inside* custom `@app.middleware("http")`
        # functions, not around them, so an exception raised here falls through to
        # ServerErrorMiddleware as a generic 500 instead of the intended 401.
        return JSONResponse(status_code=status.HTTP_401_UNAUTHORIZED, content={"detail": "Invalid or missing API token"})
    return await call_next(request)


def _extract_token(auth_header: str | None, query_token: str | None) -> str | None:
    if auth_header and auth_header.lower().startswith("bearer "):
        return auth_header[7:]
    return query_token


async def check_ws_auth(websocket: WebSocket) -> bool:
    settings = get_settings()
    token = websocket.query_params.get("token")
    auth_header = websocket.headers.get("authorization")
    extracted = _extract_token(auth_header, token)
    return extracted == settings.api_token
