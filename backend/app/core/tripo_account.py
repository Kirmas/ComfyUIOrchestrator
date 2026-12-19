"""Account-wide estimates from Studio delivery records, independent of chat allowances."""
import asyncio
import calendar
import hashlib
import logging
import time
from datetime import datetime, timezone
from typing import Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.config import BASE_DIR
from app.db.base import async_session_maker
from app.db.models import TripoDelivery

ACCOUNT = BASE_DIR / ".tripo-plan.json"
UPSTREAM = "https://raw.githubusercontent.com/Tripo-Developer/Tripo-Studio-MCP/main/"
PRICE_HASH = "e077157617da726ae8297ef36a90ea0f4e73c1949257570822d4ea7866c80133"
CATALOG_HASH = "ae55bf692306f5bfba54e0389a9788a567a19e1025f5433f224c48020add8ea8"
PLUGIN_VERSION = "0.1.16"
monitor = {"alerts": [], "checked": None}


class Plan(BaseModel):
    plan: Literal["Basic", "Starter", "Pro", "Advanced", "Max"]
    reset_day: int = Field(ge=1, le=31)
    monthly: int = Field(ge=0, le=2000000000)
    balance: int | None = Field(default=None, ge=0, le=2000000000)


def cycle_start(now, day):
    def reset(year, month):
        return datetime(year, month, min(day, calendar.monthrange(year, month)[1]), tzinfo=timezone.utc)
    current = reset(now.year, now.month)
    if current <= now:
        return current
    return reset(now.year - (now.month == 1), now.month - 1 or 12)


def configure(body):
    from app.api.routes.tripo import load, save
    data = load(ACCOUNT)
    data.update(body.model_dump(exclude={"balance"}))
    if body.balance is not None:
        data.update(corrected_at=time.time(), corrected_balance=body.balance)
    save(data, ACCOUNT)


async def current_plan():
    from app.api.routes.tripo import load
    return load(ACCOUNT).get("plan")


async def status():
    from app.api.routes.tripo import load
    data = load(ACCOUNT)
    if not data:
        return {"configured":False, **monitor}
    since = cycle_start(datetime.now(timezone.utc), data["reset_day"]).timestamp()
    base = data["monthly"]
    if data.get("corrected_at", 0) >= since:
        since, base = data["corrected_at"], data["corrected_balance"]
    async with async_session_maker() as db:
        records = await db.execute(select(TripoDelivery.estimate, TripoDelivery.result))
        costs = [price for price, info in records if info.get("submitted_at", 0) >= since]
    return {"configured":True, **{k:data[k] for k in ("plan","monthly","reset_day")},
            "balance":base - sum(x for x in costs if x is not None), "unknown":costs.count(None), **monitor}


async def watch():
    while True:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                plugin, prices = await asyncio.gather(client.get(UPSTREAM+"plugin.json"),
                    client.get(UPSTREAM+"skills/tripo-studio-mcp/references/credit-rules.md"))
                plugin.raise_for_status()
                prices.raise_for_status()
                alerts = []
                if plugin.json()["version"] != PLUGIN_VERSION:
                    alerts.append("version")
                if hashlib.sha256(prices.content).hexdigest() != PRICE_HASH:
                    alerts.append("prices")
                from app.api.routes.tripo import load, verify
                if load().get("access_token"):
                    names = (await verify())["tools"]
                    signature = hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest()
                    if signature != CATALOG_HASH:
                        alerts.append("catalog")
                monitor.update(alerts=alerts, checked=time.time(), check_failed=False)
        except (HTTPException, httpx.HTTPError, ValueError, KeyError):
            monitor["check_failed"] = True
            logging.getLogger(__name__).info("Studio upstream check unavailable")
        await asyncio.sleep(3600 if monitor.get("check_failed") else 86400)
