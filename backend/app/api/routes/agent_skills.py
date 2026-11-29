"""Global skills library for agents (models.AgentSkill).

A skill is what an agent learned with the person in one chat ("how to make
images that 3D generation handles well"), saved so later chats -- any
project, any provider -- start from it instead of from zero. The runner
puts the list (name + description) into every project chat's system prompt;
bodies are read on demand. Saving under an existing name overwrites it and
keeps the old body as `previous_body`. Deleting moves a skill to a trash bin
(`deleted_at`): agents may delete (with the person's OK -- on Claude the
runner asks Allow/Deny), so nothing an agent does here is irreversible.
"""
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import get_db
from app.db.models import AgentSkill

router = APIRouter(prefix="/api/agent-skills", tags=["agent-skills"])

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,79}$")
BODY_MAX = 50_000


class SkillSave(BaseModel):
    description: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=BODY_MAX)


def _summary(s: AgentSkill) -> dict:
    out = {"name": s.name, "description": s.description, "updated_at": s.updated_at.isoformat() if s.updated_at else None}
    if s.deleted_at:
        out["deleted_at"] = s.deleted_at.isoformat()
    return out


def _full(s: AgentSkill) -> dict:
    return {**_summary(s), "body": s.body, "has_previous": s.previous_body is not None}


async def _by_name(db: AsyncSession, name: str, *, deleted: bool = False) -> AgentSkill:
    skill = await db.scalar(select(AgentSkill).where(AgentSkill.name == name))
    if not skill or (skill.deleted_at is not None) != deleted:
        raise HTTPException(404, f"No {'deleted ' if deleted else ''}skill named {name!r}")
    return skill


@router.get("")
async def list_skills(deleted: bool = False, db: AsyncSession = Depends(get_db)):
    """Live skills, or with ?deleted=true the trash bin."""
    cond = AgentSkill.deleted_at.is_not(None) if deleted else AgentSkill.deleted_at.is_(None)
    return [_summary(s) for s in (await db.scalars(select(AgentSkill).where(cond).order_by(AgentSkill.name))).all()]


@router.get("/{name}")
async def get_skill(name: str, db: AsyncSession = Depends(get_db)):
    return _full(await _by_name(db, name))


@router.put("/{name}")
async def save_skill(name: str, payload: SkillSave, db: AsyncSession = Depends(get_db)):
    """Create, or overwrite (old body kept as previous_body). Saving under the
    name of a deleted skill brings it back with the new text."""
    if not NAME_RE.match(name):
        raise HTTPException(422, "Skill name: 2-80 chars, lowercase latin letters, digits and '-', e.g. 'images-for-3d'")
    skill = await db.scalar(select(AgentSkill).where(AgentSkill.name == name))
    if skill is None:
        skill = AgentSkill(name=name, description=payload.description.strip(), body=payload.body)
        db.add(skill)
    else:
        if skill.body != payload.body:
            skill.previous_body = skill.body
        skill.description = payload.description.strip()
        skill.body = payload.body
        skill.deleted_at = None
    await db.commit()
    await db.refresh(skill)
    return _full(skill)


@router.post("/{name}/restore-previous")
async def restore_previous(name: str, db: AsyncSession = Depends(get_db)):
    skill = await _by_name(db, name)
    if skill.previous_body is None:
        raise HTTPException(409, "No previous version to restore")
    skill.body, skill.previous_body = skill.previous_body, skill.body
    await db.commit()
    await db.refresh(skill)
    return _full(skill)


@router.delete("/{name}")
async def delete_skill(name: str, db: AsyncSession = Depends(get_db)):
    """Into the trash bin, not gone: POST /{name}/undelete brings it back."""
    skill = await _by_name(db, name)
    skill.deleted_at = datetime.now(timezone.utc)
    await db.commit()
    return {"deleted": name, "restorable": True}


@router.post("/{name}/undelete")
async def undelete_skill(name: str, db: AsyncSession = Depends(get_db)):
    skill = await _by_name(db, name, deleted=True)
    skill.deleted_at = None
    await db.commit()
    await db.refresh(skill)
    return _full(skill)
