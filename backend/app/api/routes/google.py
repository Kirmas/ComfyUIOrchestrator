"""Google Gemini API nodes: price estimate and the locally kept prepaid balance."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.core import google_nodes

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
