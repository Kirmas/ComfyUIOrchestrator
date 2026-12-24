"""A chat's Google allowance in dollars: the person approves the total once, the
agent's runs reserve their estimate from it and settle at the real price."""
from sqlalchemy import update

from app.db.base import async_session_maker
from app.db.models import GoogleBudget, GoogleCharge

OVERRUN = 1.05  # "a little over is fine": 5% of the approved total


async def status(chat_id: str) -> dict:
    async with async_session_maker() as db:
        row = await db.get(GoogleBudget, chat_id)
        limit, spent = (row.ceiling, row.spent) if row else (0, 0)
        return {"limit_usd": limit, "spent_usd": round(spent, 4), "remaining_usd": round(max(0, limit - spent), 4)}


async def set_limit(chat_id: str, limit: float) -> dict:
    from app.api.routes.agent_chats import ask_person
    if not 0 <= limit <= 10_000:
        raise ValueError("Invalid dollar limit")
    await ask_person(chat_id, "Google budget",
                     f"Ліміт Google для цього чату: ${limit:.2f}. Уже витрачене враховується, перевищення до 5% дозволене.",
                     {"chat_id": chat_id, "limit_usd": limit})
    async with async_session_maker() as db:
        row = await db.get(GoogleBudget, chat_id)
        if row:
            row.ceiling = limit
        else:
            db.add(GoogleBudget(chat_id=chat_id, ceiling=limit, spent=0))
        await db.commit()
    return await status(chat_id)


async def add_spent(db, chat_id: str, usd: float) -> None:
    await db.execute(update(GoogleBudget).where(GoogleBudget.chat_id == chat_id).values(spent=GoogleBudget.spent + usd))


async def admit(chat_id: str, items: list[tuple], *, what: str) -> None:
    """Let an agent's run through, or raise. `items` is (node_id, price of one
    variant, variants). Inside the allowance the estimate is reserved without a
    word; otherwise the person gets one Allow card for the whole run (and what
    they allow that way doesn't count against the allowance)."""
    from app.api.routes.agent_chats import ask_person
    total = sum(price * count for _, price, count in items)
    async with async_session_maker() as db:
        reserved = bool((await db.execute(update(GoogleBudget).where(
            GoogleBudget.chat_id == chat_id, GoogleBudget.ceiling > 0,
            GoogleBudget.spent + total <= GoogleBudget.ceiling * OVERRUN,
        ).values(spent=GoogleBudget.spent + total))).rowcount)
        if reserved:
            for node_id, price, count in items:
                await db.merge(GoogleCharge(node_id=node_id, chat_id=chat_id, per_job=price, jobs=count))
            await db.commit()
            return
    left = await status(chat_id)
    limit = f"ліміт чату ${left['limit_usd']:.2f}, лишилось ${left['remaining_usd']:.2f}" if left["limit_usd"] else "ліміт чату не заданий"
    await ask_person(chat_id, "Google " + what, f"{what}: ≈ ${total:.3f} ({limit}). Окремий дозвіл на цей запуск.",
                     {"nodes": [str(n) for n, _, _ in items], "estimate_usd": round(total, 4)})


async def settle(db, node_id, assets) -> None:
    """One variant delivered: swap its reserved estimate for the real price."""
    usd = sum((a.meta or {}).get("google_usd", 0) for a in assets)
    row = await db.get(GoogleCharge, node_id)
    if row and usd and row.jobs > 0:
        await add_spent(db, row.chat_id, usd - row.per_job)
        row.jobs -= 1


async def release(db, node_id) -> None:
    """The node is finished: give back what variants that failed still hold."""
    row = await db.get(GoogleCharge, node_id)
    if row:
        await add_spent(db, row.chat_id, -row.per_job * row.jobs)
        await db.delete(row)


async def move(db, old_node_id, new_node_id) -> None:
    """A re-roll runs as a new node."""
    row = await db.get(GoogleCharge, old_node_id)
    if row:
        db.add(GoogleCharge(node_id=new_node_id, chat_id=row.chat_id, per_job=row.per_job, jobs=row.jobs))
        await db.delete(row)
