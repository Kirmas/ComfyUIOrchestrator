"""Google Gemini API nodes: price estimate and the locally kept prepaid balance."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.nodes import _reject_if_locked
from app.core import google_batch, google_nodes
from app.core.node_types import resolve_effective_template
from app.db.base import get_db
from app.db.models import Node, NodeStatus

router = APIRouter(prefix="/api/google", tags=["google"])


@router.get("/account")
async def account():
    return google_nodes.status()


class Account(BaseModel):
    balance: float | None = Field(default=None, ge=0, le=1_000_000)
    monthly_credit: float = Field(default=10.0, ge=0, le=10_000)
    reset_day: int = Field(default=1, ge=1, le=31)


@router.put("/account")
async def update_account(body: Account):
    return google_nodes.configure(body.balance, body.monthly_credit, body.reset_day)


class Estimate(BaseModel):
    operation: str
    params: dict = {}


@router.post("/estimate")
async def estimate(body: Estimate):
    try:
        return {"usd": google_nodes.estimate(body.operation, body.params)}
    except (ValueError, KeyError) as exc:
        raise HTTPException(422, str(exc)) from exc


class Batch(BaseModel):
    node_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)
    chat_id: str | None = None


@router.post("/batch")
async def batch(body: Batch, db: AsyncSession = Depends(get_db)):
    """Send several image nodes to Google's Batch API together (half price)."""
    from app.worker.tasks import has_room_for_output
    nodes, total = [], 0.0
    for node_id in dict.fromkeys(body.node_ids):
        node = await db.get(Node, node_id, with_for_update=True)
        if not node or node.node_type != google_batch.NODE_TYPE:
            raise HTTPException(422, f"{node_id}: only Google image nodes can be batched")
        await _reject_if_locked(db, node)
        if node.status in (NodeStatus.queued, NodeStatus.running):
            raise HTTPException(409, f"{node_id}: already generating")
        effective = await resolve_effective_template(db, node)
        if not await has_room_for_output(db, node, effective.settles_output):
            raise HTTPException(409, f"{node_id}: no room for its output cell")
        nodes.append(node)
        total += google_nodes.estimate("image", {**(node.params or {}), "batch": True}) * max(1, node.requested_variants)
    balance = google_nodes.status().get("balance")
    if balance is not None and balance < total:
        raise HTTPException(409, f"Estimated ${total:.3f} is above the remaining Google balance ${balance:.2f}")
    return {"estimate_usd": round(total, 4), "batches": await google_batch.create(db, nodes, body.chat_id)}
