"""Agent chats: a thin proxy to the agent runner (agent_runner/runner.py).

The runner is a separate process on purpose -- a chat has to outlive this
service restarting (every deploy restarts it). So nothing about a chat lives
here: this module only authenticates the browser (the usual API token, via
auth_middleware), fills in what the runner can't know on its own (for a
project chat: the project's name, this instance's MCP URL and token), and
relays. Which kinds of chat exist ("project", and "dev" when the runner has it
enabled) and what each may do is the runner's business, not this module's.

The event stream is the one piece worth a note: it is Server-Sent Events end
to end, keyed by the runner's per-chat sequence number. When this service
restarts, the browser's EventSource reconnects on its own and sends
Last-Event-ID, which is forwarded, so the transcript resumes exactly where it
stopped while the agent kept working in the runner the whole time.
"""

import asyncio
import io
import base64
import json
import re
import uuid
from typing import Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.datastructures import Headers, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core import google_nodes
from app.core.bridge import hub
from app.api.routes.assets import resolve_download_name
from app.api.routes.nodes import upload_asset_to_node
from app.db.base import get_db
from app.core.proxmox_power import power_manager
from app.core.storage import get_storage
from app.core.asset_preview import build_fit
from app.db.models import Asset, Project

router = APIRouter(prefix="/api/agent-chats", tags=["agent-chats"])


class AgentChatCreate(BaseModel):
    kind: str = "project"
    # Project chats only; a dev chat works on the codebase, not on a project.
    project_id: uuid.UUID | None = None
    # None = the runner's default. The runner owns the lists and validates.
    model: str | None = None
    permission_mode: str | None = None  # dev chats only
    # Which agent CLI answers (claude | codex | agy); None = the runner's default.
    provider: str | None = None
    effort: str | None = None  # the runner validates against the provider's list
    fast_mode: bool | None = None
    orchestrator_mode: bool | None = None
    auto_resume_on_reset: bool | None = None
    # PC chats only: a connected companion (GET /api/bridge/clients) and one of
    # the folders it offers.
    pc_client_id: str | None = None
    folder: str | None = None


class PcTaskCreate(BaseModel):
    """scripts/pc_task.py: a folder and a brief for the agent on the person's PC."""
    provider: str | None = None
    pc_client_id: str | None = None  # None = the only one connected
    chat_id: str | None = None  # the next round of an earlier task
    from_chat: str = Field(pattern=r"^(?:[0-9a-f]{12}|[0-9a-fA-F-]{36})$")  # source of provider and recipient of result
    name: str = Field(default="", max_length=80)
    root: str
    brief: str = Field(min_length=1, max_length=50000)
    zip: str  # base64
    model: str | None = None
    effort: str | None = None


class AgentChatUpdate(BaseModel):
    model: str | None = None
    permission_mode: str | None = None
    effort: str | None = None  # "" = the CLI's own default
    fast_mode: bool | None = None
    orchestrator_mode: bool | None = None
    auto_resume_on_reset: bool | None = None
    done: bool | None = None  # hidden from the list unless "show done" is on


class PermissionDecision(BaseModel):
    decision: str  # allow | allow_session | deny -- the runner validates


class QuestionAnswer(BaseModel):
    answers: dict[str, str]  # question text -> answer; the runner validates


class HandoffCreate(BaseModel):
    target: str
    task: str = Field(max_length=4000)
    reason: str = Field(max_length=300)
    done_so_far: str = Field(default="", max_length=2000)
    focus: list[str] = Field(default_factory=list, max_length=20)


class HandoffDecision(BaseModel):
    decision: str  # allow_once | allow_always | deny_once | deny_always


class ChatTransferCreate(BaseModel):
    provider: str
    model: str | None = None
    effort: str | None = None
    auto_start: bool = False


class HandoffProfileUpdate(BaseModel):
    target: str = Field(max_length=200)
    good_for: str = Field(max_length=300)
    appetite: str = Field(max_length=300)
    draws_natively: bool = False


class HandoffRulesUpdate(BaseModel):
    rules: dict[str, str] = Field(default_factory=dict)


class AgentImage(BaseModel):
    media_type: str
    data: str  # base64; the runner validates type, size and which chats take them


class AgentMediaAttach(BaseModel):
    asset_id: uuid.UUID
    caption: str = Field(default="", max_length=1000)


class ChatAttachmentImport(BaseModel):
    node_id: uuid.UUID
    name: str = Field(pattern=r"^[0-9a-f]{32}\.(png|jpg|gif|webp)$")


class AgentFile(BaseModel):
    name: str = Field(max_length=255)
    data: str  # base64; the runner validates size and which chats take files


class AgentMessage(BaseModel):
    text: str = ""
    images: list[AgentImage] = []
    files: list[AgentFile] = []
    task_update: bool = False
    origin: Literal["person", "system", "other_agent"] | None = None
    from_chat: str | None = None
    from_chat_title: str | None = None


class AgentTtsRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    lang: str = "uk"


def _runner() -> httpx.AsyncClient:
    settings = get_settings()
    return httpx.AsyncClient(
        base_url=settings.agent_runner_url,
        headers={"Authorization": f"Bearer {settings.api_token}"},
        timeout=httpx.Timeout(30.0),
    )


async def _call(method: str, path: str, **kwargs) -> Response:
    try:
        async with _runner() as client:
            res = await client.request(method, path, **kwargs)
    except httpx.TransportError as exc:
        raise HTTPException(503, f"Agent runner is not reachable ({exc.__class__.__name__}). Is the comfy-agent-runner user service running?")
    return Response(content=res.content, status_code=res.status_code, media_type=res.headers.get("content-type"))


CHAT_ID_RE = re.compile(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}")


async def ask_person(chat_id: str, tool: str, description: str, details: dict | None = None) -> None:
    """Put an Allow / Deny card in the calling agent's chat (runner
    request_approval) and wait for the person. Returns only on Allow; any
    other outcome raises with a message meant for the agent. Python-only on
    purpose: no REST route, so the only way an agent gets an "allow" is the
    person clicking it."""
    if not CHAT_ID_RE.fullmatch(chat_id or ""):
        raise HTTPException(400, "chat_id is required: pass your current Agent chat_id from your session instructions")
    settings = get_settings()
    try:
        async with httpx.AsyncClient(
            base_url=settings.agent_runner_url,
            headers={"Authorization": f"Bearer {settings.api_token}"},
            timeout=httpx.Timeout(10.0, read=None),
        ) as client:
            res = await client.post(f"/chats/{chat_id}/approvals", json={"tool": tool, "description": description, "input": details or {}})
    except httpx.TransportError as exc:
        raise HTTPException(503, f"Can't ask the person: agent runner not reachable ({exc.__class__.__name__})")
    if res.status_code != 200:
        raise HTTPException(res.status_code, (res.json().get("detail") if res.content else None) or "Can't ask the person")
    decision = res.json().get("decision")
    if decision == "allow":
        return
    raise HTTPException(403, {
        "deny": "The person denied this. Don't retry; ask them what they want instead.",
        "timeout": "The person didn't answer within 10 minutes. Nothing was changed.",
        "cancelled": "The chat was stopped. Nothing was changed.",
    }.get(decision, f"Not approved ({decision}). Nothing was changed."))


async def _resolve_gemini_key() -> str | None:
    try:
        return await google_nodes.api_key()
    except RuntimeError:
        return None


@router.get("/tts/status")
async def tts_status():
    if get_settings().google_tts_api_key:
        return {"available": True}
    return {"available": bool(await _resolve_gemini_key())}


@router.post("/tts")
async def synthesize_tts(req: AgentTtsRequest):
    settings = get_settings()
    text = req.text.strip()
    if not text:
        raise HTTPException(400, "Text is empty")
    if settings.google_tts_api_key:
        is_uk = req.lang.lower().startswith("uk")
        lang_code = "uk-UA" if is_uk else "en-US"
        voice_name = settings.google_tts_voice_uk if is_uk else settings.google_tts_voice_en
        payload = {
            "input": {"text": text},
            "voice": {"languageCode": lang_code, "name": voice_name},
            "audioConfig": {"audioEncoding": "MP3"},
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
                res = await client.post(
                    "https://texttospeech.googleapis.com/v1/text:synthesize",
                    headers={"X-Goog-Api-Key": settings.google_tts_api_key},
                    json=payload,
                )
        except httpx.TransportError as exc:
            raise HTTPException(502, f"Google TTS unreachable ({exc.__class__.__name__})")
        if res.status_code != 200:
            detail = ""
            try:
                detail = (res.json().get("error") or {}).get("message") or ""
            except Exception:
                pass
            raise HTTPException(502, f"Google TTS failed ({res.status_code}){': ' + detail if detail else ''}")
        audio_b64 = res.json().get("audioContent")
        if not audio_b64:
            raise HTTPException(502, "Google TTS returned empty audio")
        return Response(content=base64.b64decode(audio_b64), media_type="audio/mpeg")

    key = await _resolve_gemini_key()
    if not key:
        raise HTTPException(503, "No Google API key configured")
    cyrillic = len(re.findall(r"[а-яА-ЯіІїЇєЄґҐ]", text))
    latin = len(re.findall(r"[a-zA-Z]", text))
    use_uk = cyrillic > 0 and (cyrillic >= latin or cyrillic / max(1, cyrillic + latin) >= 0.3)
    lang_code = "uk-UA" if use_uk else "en-US"
    model = google_nodes.SPEECH_MODELS[0]  # gemini-3.8-flash-tts
    body = {
        "contents": [{"role": "user", "parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "languageCode": lang_code,
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Kore"}},
            },
        },
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
            res = await client.post(
                google_nodes.ENDPOINT.format(model=model),
                headers={"x-goog-api-key": key},
                json=body,
            )
    except httpx.TransportError as exc:
        raise HTTPException(502, f"Gemini TTS unreachable ({exc.__class__.__name__})")
    if res.status_code >= 400:
        detail = ""
        try:
            detail = (res.json().get("error") or {}).get("message") or ""
        except Exception:
            pass
        raise HTTPException(502, f"Gemini TTS failed ({res.status_code}){': ' + detail[:300] if detail else ''}")
    data = res.json()
    for cand in data.get("candidates", []):
        for part in cand.get("content", {}).get("parts", []):
            inline = part.get("inlineData") or part.get("inline_data")
            if not inline or not inline.get("data"):
                continue
            raw = base64.b64decode(inline["data"])
            mime = inline.get("mimeType") or inline.get("mime_type") or "audio/wav"
            if mime.startswith(("audio/L16", "audio/pcm")):
                rate = 24000
                if "rate=" in mime:
                    rate = int(mime.split("rate=")[1].split(";")[0])
                raw, mime = google_nodes._wav(raw, rate), "audio/wav"
            mime = mime.split(";")[0]
            est = google_nodes.estimate("speech", {"prompt": text, "model": model})
            actual = google_nodes._actual("speech", model, data.get("usageMetadata"), est)
            await google_nodes.record_spend("speech", model, actual)
            return Response(content=raw, media_type=mime)
    raise HTTPException(502, "Gemini TTS returned empty audio")


@router.get("")
async def list_chats(project_id: uuid.UUID | None = None):
    return await _call("GET", "/chats", params={"project_id": str(project_id)} if project_id else None)


# Declared before "/{chat_id}" so "models"/"kinds" aren't taken for a chat id.
@router.get("/models")
async def list_models():
    return await _call("GET", "/models")


@router.get("/kinds")
async def list_kinds():
    """Which kinds of chat this runner offers -- "dev" only when enabled there."""
    return await _call("GET", "/kinds")


@router.get("/limits")
async def get_limits():
    """The last usage-limit reading per provider (session / weekly windows)."""
    return await _call("GET", "/limits")


@router.post("/limits/{provider}")
async def refresh_limits(provider: str):
    """Take a fresh reading now: a tiny turn on that CLI, a few seconds."""
    return await _call("POST", f"/limits/{provider}", timeout=httpx.Timeout(120.0))


@router.post("/runner/restart", status_code=202)
async def restart_runner():
    """Restart comfy-agent-runner without SSH: it exits and systemd brings it
    back. Sessions' CLI processes die with it; the page resumes by itself."""
    return await _call("POST", "/restart")


@router.get("/cli-versions")
async def cli_versions(refresh: bool = False):
    """Installed vs newest version of each agent CLI (agent_runner/cli_updates.py)."""
    return await _call("GET", "/cli-versions", params={"refresh": "1"} if refresh else None)


@router.post("/cli-versions/{provider}/update")
async def update_cli(provider: str):
    """Run that CLI's own `update` command; can take minutes (a download)."""
    return await _call("POST", f"/cli-versions/{provider}/update", timeout=httpx.Timeout(660.0))


@router.get("/logins")
async def list_logins():
    """Each CLI's sign-in state (agent_runner/cli_login.py)."""
    return await _call("GET", "/logins", timeout=httpx.Timeout(60.0))


class LoginStep(BaseModel):
    code: str = Field(default="", max_length=4000)


@router.post("/logins/{provider}")
async def login_step(provider: str, body: LoginStep):
    """Start a sign-in, or hand it the code the person got."""
    return await _call("POST", f"/logins/{provider}", json=body.model_dump(), timeout=httpx.Timeout(60.0))


@router.delete("/logins/{provider}")
async def cancel_login(provider: str):
    return await _call("DELETE", f"/logins/{provider}", timeout=httpx.Timeout(60.0))


@router.get("/handoff-rules")
async def get_handoff_rules():
    return await _call("GET", "/handoff/rules")


@router.put("/handoff-rules")
async def update_handoff_rules(payload: HandoffRulesUpdate):
    return await _call("PUT", "/handoff/rules", json=payload.model_dump())


@router.get("/handoff-profiles")
async def get_handoff_profiles():
    return await _call("GET", "/handoff/profiles")


@router.put("/handoff-profiles")
async def update_handoff_profile(payload: HandoffProfileUpdate):
    return await _call("PUT", "/handoff/profiles", json=payload.model_dump())


@router.post("")
async def create_chat(payload: AgentChatCreate, db: AsyncSession = Depends(get_db)):
    # api_url/api_token (this instance's own, same as the night self-check
    # below) let the runner call back POST /api/push/notify when a turn
    # finishes -- see runner.py's Chat.set_status.
    body: dict = {
        "kind": payload.kind,
        "provider": payload.provider,
        "model": payload.model,
        "effort": payload.effort,
        "fast_mode": payload.fast_mode,
        "orchestrator_mode": payload.orchestrator_mode,
        "auto_resume_on_reset": payload.auto_resume_on_reset,
        "permission_mode": payload.permission_mode,
        **_self_check(),
    }
    if payload.kind == "project":
        if not payload.project_id:
            raise HTTPException(400, "A project chat needs project_id")
        project = await db.get(Project, payload.project_id)
        if not project:
            raise HTTPException(404, "Project not found")
        settings = get_settings()
        body |= {
            "project_id": str(project.id),
            "project_name": project.name,
            "mcp_url": settings.agent_mcp_url,
            "mcp_token": settings.api_token,
        }
    if payload.kind == "pc":
        from app.api.routes.bridge import pc_for_chat  # bridge.py imports this module

        body["pc"] = pc_for_chat(payload.pc_client_id, payload.folder, provider=payload.provider or "claude")
    # Any other kind goes through as-is: the runner owns the list of kinds
    # and refuses what it doesn't offer (e.g. "dev" when not enabled there).
    return await _call("POST", "/chats", json=body)


@router.post("/pc-tasks", status_code=201)
async def create_pc_task(payload: PcTaskCreate):
    from app.api.routes.bridge import pc_for_chat  # bridge.py imports this module

    origin = await _call("GET", f"/chats/{payload.from_chat}")
    if origin.status_code != 200:
        return origin
    provider = json.loads(origin.body).get("provider") or "claude"
    if payload.provider and payload.provider != provider:
        raise HTTPException(403, "PC tasks must use the requesting chat's provider")
    # Older runners ignore the provider field and always start Claude.
    if provider != "claude":
        result = await list_models()
        if result.status_code != 200:
            return result
        models = json.loads(result.body)
        if not any(p["id"] == provider and p.get("pc_modes") for p in models["providers"]):
            raise HTTPException(409, "The agent runner does not yet support this provider on PC. Restart the runner.")
    body = payload.model_dump(exclude={"pc_client_id"}) | _self_check()
    body["provider"] = provider
    if not payload.chat_id:
        client_id = payload.pc_client_id
        if client_id is None:
            pcs = [c for c in hub.clients() if c.app == "pc"]
            if len(pcs) > 1:
                raise HTTPException(400, "Several PCs are connected, name one: " + ", ".join(f"{c.id} ({c.name})" for c in pcs))
            client_id = pcs[0].id if pcs else None
        # The PC keeps one folder per task name, so the next round of the same
        # plugin still has its build cache.
        body["pc"] = pc_for_chat(client_id, None, task=re.sub(r"[^A-Za-z0-9_-]+", "-", payload.name).strip("-")[:60] or "task",
                                 provider=provider)
    return await _call("POST", "/pc-tasks", json=body, timeout=120.0)


@router.get("/{chat_id}")
async def get_chat(chat_id: str):
    return await _call("GET", f"/chats/{chat_id}")


@router.patch("/{chat_id}")
async def update_chat(chat_id: str, payload: AgentChatUpdate):
    return await _call("PATCH", f"/chats/{chat_id}", json=payload.model_dump(exclude_none=True))


@router.delete("/{chat_id}")
async def delete_chat(chat_id: str):
    return await _call("DELETE", f"/chats/{chat_id}")


@router.post("/{chat_id}/messages")
async def post_message(chat_id: str, payload: AgentMessage):
    # Files can be tens of MB: longer than the usual 30 s to hand them over.
    body = payload.model_dump(exclude_none=True)
    body["text"] = await power_manager.on_chat_message(chat_id, payload.text, task_update=payload.task_update)
    return await _call("POST", f"/chats/{chat_id}/messages", json=body, timeout=httpx.Timeout(600.0))


@router.post("/{chat_id}/queue/{qid}/now")
async def queue_send_now(chat_id: str, qid: str):
    return await _call("POST", f"/chats/{chat_id}/queue/{qid}/now")


@router.delete("/{chat_id}/queue/{qid}")
async def queue_remove(chat_id: str, qid: str):
    return await _call("DELETE", f"/chats/{chat_id}/queue/{qid}")


@router.get("/{chat_id}/attachments/{name}")
async def get_attachment(chat_id: str, name: str, preview: bool = False, download: bool = False):
    """A picture sent in a message, for the transcript (<img>, so the token
    comes as ?token=, which auth_middleware accepts)."""
    res = await _call("GET", f"/chats/{chat_id}/attachments/{name}")
    if res.status_code == 200:
        if preview and not download and res.headers.get("content-type", "").startswith("image/"):
            fitted = await asyncio.to_thread(build_fit, res.body, 768)
            if fitted is not None:
                res = Response(fitted, media_type="image/webp")
        res.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        if download:
            res.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(name, safe='')}"
    return res


@router.get("/{chat_id}/attachments")
async def list_chat_attachments(chat_id: str):
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id):
        raise HTTPException(400, "Invalid chat id or session UUID")
    return await _call("GET", f"/chats/{chat_id}/attachments")


@router.post("/{chat_id}/import-attachment", status_code=201)
async def import_chat_attachment(chat_id: str, payload: ChatAttachmentImport, db: AsyncSession = Depends(get_db)):
    """Runner reads its private file; reuse the ordinary node upload rules.

    Never accept local paths or URLs, and never request a preview rendition.
    """
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id):
        raise HTTPException(400, "Invalid chat id or session UUID")
    res = await _call("GET", f"/chats/{chat_id}/attachments/{payload.name}")
    if res.status_code != 200:
        return res
    file = UploadFile(filename=payload.name, file=io.BytesIO(res.body),
                      headers=Headers({"content-type": res.headers.get("content-type", "application/octet-stream")}))
    try:
        return await upload_asset_to_node(payload.node_id, file, kind=None, db=db)
    finally:
        await file.close()


@router.post("/{chat_id}/media")
async def attach_media(chat_id: str, payload: AgentMediaAttach, db: AsyncSession = Depends(get_db)):
    """Show an existing asset in the Agent transcript, for any provider.

    Only asset ids/metadata cross the runner boundary; files remain in storage
    and the browser uses normal authenticated asset routes, including ranges.
    """
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id):
        raise HTTPException(400, "Invalid chat id or session UUID")
    asset = await db.get(Asset, payload.asset_id)
    if not asset:
        raise HTTPException(404, "Asset not found")
    if not get_storage().path_of(asset.storage_key).is_file():
        raise HTTPException(404, "Asset file missing")
    name = await resolve_download_name(db, asset)
    return await _call("POST", f"/chats/{chat_id}/media", json={
        "asset_id": str(asset.id), "mime_type": asset.mime_type,
        "name": name, "caption": payload.caption,
    })


@router.post("/{chat_id}/stop")
async def stop_chat(chat_id: str):
    return await _call("POST", f"/chats/{chat_id}/stop")


@router.post("/{chat_id}/permissions/{request_id}")
async def decide_permission(chat_id: str, request_id: str, payload: PermissionDecision):
    return await _call("POST", f"/chats/{chat_id}/permissions/{request_id}", json={"decision": payload.decision})


@router.post("/{chat_id}/questions/{request_id}")
async def answer_question(chat_id: str, request_id: str, payload: QuestionAnswer):
    return await _call("POST", f"/chats/{chat_id}/questions/{request_id}", json={"answers": payload.answers})


@router.get("/{chat_id}/handoff-targets")
async def get_handoff_targets(chat_id: str):
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id):
        raise HTTPException(400, "Invalid chat id or session UUID")
    return await _call("GET", f"/chats/{chat_id}/handoff-targets")


@router.post("/{chat_id}/handoff")
async def request_handoff(chat_id: str, payload: HandoffCreate):
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id):
        raise HTTPException(400, "Invalid chat id or session UUID")
    return await _call("POST", f"/chats/{chat_id}/handoff", json=payload.model_dump())


@router.post("/{chat_id}/handoffs/{request_id}")
async def decide_handoff(chat_id: str, request_id: str, payload: HandoffDecision):
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id):
        raise HTTPException(400, "Invalid chat id or session UUID")
    return await _call("POST", f"/chats/{chat_id}/handoffs/{request_id}", json=payload.model_dump())


@router.post("/{chat_id}/transfer")
async def transfer_chat(chat_id: str, payload: ChatTransferCreate):
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-fA-F-]{36}", chat_id):
        raise HTTPException(400, "Invalid chat id or session UUID")
    return await _call("POST", f"/chats/{chat_id}/transfer", json=payload.model_dump())


# --- night mode (agent_runner/night.py) -------------------------------------
# Bug reports from agents (the MCP report_bug tool) and the morning decision.
# All of it happens in the runner; this only proxies, and adds what the runner
# needs to health-check this instance after a deploy: its URL and token.

reports_router = APIRouter(prefix="/api/agent-reports", tags=["agent-chats"])
night_router = APIRouter(prefix="/api/agent-night", tags=["agent-chats"])


class BugReport(BaseModel):
    summary: str
    details: str


class NightUpdate(BaseModel):
    accept_reports: bool


def _self_check() -> dict:
    settings = get_settings()
    return {"api_url": settings.agent_mcp_url.split("/mcp")[0], "api_token": settings.api_token}


@reports_router.post("")
async def create_report(payload: BugReport):
    return await _call("POST", "/reports", json={**payload.model_dump(), **_self_check()})


@reports_router.get("/{report_id}")
async def get_report(report_id: str):
    return await _call("GET", f"/reports/{report_id}")


@night_router.get("")
async def night_status():
    return await _call("GET", "/night")


@night_router.patch("")
async def night_update(payload: NightUpdate):
    return await _call("PATCH", "/night", json=payload.model_dump())


@night_router.get("/diff")
async def night_diff():
    return await _call("GET", "/night/diff")


@night_router.post("/{action}")
async def night_finish(action: str):
    """accept | reject -- the morning decision for the whole night session.
    Can take minutes on reject (it redeploys), hence the long timeout."""
    try:
        async with httpx.AsyncClient(
            base_url=get_settings().agent_runner_url,
            headers={"Authorization": f"Bearer {get_settings().api_token}"},
            timeout=httpx.Timeout(2400.0),
        ) as client:
            res = await client.post(f"/night/{action}", json=_self_check())
    except httpx.TransportError as exc:
        raise HTTPException(503, f"Agent runner is not reachable ({exc.__class__.__name__})")
    return Response(content=res.content, status_code=res.status_code, media_type=res.headers.get("content-type"))


@router.get("/{chat_id}/events")
async def chat_events(chat_id: str, request: Request):
    settings = get_settings()
    headers = {"Authorization": f"Bearer {settings.api_token}"}
    last_id = request.headers.get("last-event-id")
    if last_id:
        headers["Last-Event-ID"] = last_id
    client = httpx.AsyncClient(base_url=settings.agent_runner_url, timeout=httpx.Timeout(10.0, read=None))
    try:
        # Forward `after` only -- never the query-string token the browser
        # authenticated with.
        params = {"after": after} if (after := request.query_params.get("after")) else None
        upstream = await client.send(client.build_request("GET", f"/chats/{chat_id}/events", headers=headers, params=params), stream=True)
    except httpx.TransportError:
        await client.aclose()
        # EventSource treats a non-200 as fatal and stops retrying; the page
        # shows the runner as down and offers a manual reconnect instead.
        raise HTTPException(503, "Agent runner is not reachable")
    if upstream.status_code != 200:
        body = await upstream.aread()
        await upstream.aclose()
        await client.aclose()
        return Response(content=body, status_code=upstream.status_code, media_type=upstream.headers.get("content-type"))

    async def relay():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        except httpx.TransportError:
            # Runner went away mid-stream; ending the response makes the
            # browser reconnect with its Last-Event-ID.
            pass
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(relay(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
