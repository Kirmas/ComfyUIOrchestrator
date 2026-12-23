import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import comfy_log
from app.core.logging_setup import log_file_path
from app.db.base import get_db
from app.db.models import Backend, BackendKind

router = APIRouter(prefix="/api/logs", tags=["logs"])


@router.get("")
async def tail_logs(lines: int = Query(300, ge=1, le=5000)):
    path = log_file_path()
    if not path.exists():
        return {"lines": []}
    with path.open("r", errors="replace") as f:
        content = f.readlines()
    return {"lines": [line.rstrip("\n") for line in content[-lines:]]}


@router.delete("", status_code=204)
async def clear_logs():
    """Truncates the log file in place (doesn't unlink it) -- the running
    RotatingFileHandler keeps its file descriptor open on the same inode, so
    this is safe to do while the app is up, unlike deleting/recreating the
    file out from under it."""
    path = log_file_path()
    if path.exists():
        path.write_text("")


@router.get("/comfy")
async def comfy_status(db: AsyncSession = Depends(get_db)):
    """Every ComfyUI and whether it is working, silent, idle or down."""
    comfy_log.watch()
    rows = (await db.execute(
        select(Backend).where(Backend.kind == BackendKind.comfyui, Backend.is_active.is_(True)).order_by(Backend.created_at)
    )).scalars().all()
    return [{"id": str(b.id), "name": b.name, **comfy_log.get_log(b.id).status()} for b in rows]


@router.get("/comfy/{backend_id}")
async def comfy_lines(backend_id: uuid.UUID, lines: int = Query(500, ge=1, le=3000), db: AsyncSession = Depends(get_db)):
    if not await db.get(Backend, backend_id):
        raise HTTPException(404, "Backend not found")
    comfy_log.watch()
    return {"lines": list(comfy_log.get_log(backend_id).lines)[-lines:]}
