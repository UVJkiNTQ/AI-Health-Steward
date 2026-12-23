"""Family member CRUD endpoints (soft-delete)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import List

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.family import FamilyMember
from app.schemas.family import (
    FamilyMemberCreate,
    FamilyMemberResponse,
    FamilyMemberUpdate,
)

router = APIRouter(prefix="/members", tags=["members"])


@router.post(
    "",
    response_model=FamilyMemberResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_member(
    payload: FamilyMemberCreate,
    db: AsyncSession = Depends(get_db),
) -> FamilyMember:
    data = payload.model_dump(exclude_unset=True)
    if 'relationship' in data:
        data['member_relation'] = data.pop('relationship')
    # Ensure computed BMI is included
    if payload.bmi is not None:
        data['bmi'] = payload.bmi
    member = FamilyMember(**data)
    db.add(member)
    await db.flush()
    await db.refresh(member)
    return _to_response(member)


@router.get("", response_model=List[FamilyMemberResponse])
async def list_members(db: AsyncSession = Depends(get_db)) -> List[FamilyMember]:
    result = await db.execute(
        select(FamilyMember).where(FamilyMember.is_deleted.is_(False)).order_by(FamilyMember.id)
    )
    members = list(result.scalars().all())
    return [_to_response(m) for m in members]


@router.get("/{member_id}", response_model=FamilyMemberResponse)
async def get_member(member_id: int, db: AsyncSession = Depends(get_db)) -> FamilyMember:
    member = await _get_member_or_404(db, member_id)
    return _to_response(member)


@router.put("/{member_id}", response_model=FamilyMemberResponse)
async def update_member(
    member_id: int,
    payload: FamilyMemberUpdate,
    db: AsyncSession = Depends(get_db),
) -> FamilyMember:
    member = await _get_member_or_404(db, member_id)
    data = payload.model_dump(exclude_unset=True)
    if "relationship" in data:
        data["member_relation"] = data.pop("relationship")
    from app.core.utils import compute_age
    from app.core.reference_ranges import evaluate_metric, known_metric_names
    from app.models.health import MetricRecord
    old_age = compute_age(member.birth_date)
    if "weight" in data or "height" in data:
        latest = await db.scalar(select(MetricRecord.value).where(
            MetricRecord.member_id == member_id, MetricRecord.metric_name == "weight",
            MetricRecord.value.is_not(None)
        ).order_by(MetricRecord.measured_at.desc(), MetricRecord.id.desc()).limit(1))
        if latest is not None:
            data["weight"] = latest
        data.pop("bmi", None)
    # Recompute BMI if height/weight changed and bmi not explicitly provided
    if ("height" in data or "weight" in data) and "bmi" not in data:
        height = data.get("height", member.height)
        weight = data.get("weight", member.weight)
        data["bmi"] = round(weight / (height / 100) ** 2, 1) if height and weight else None
    for key, value in data.items():
        if value is None and not getattr(FamilyMember, key).property.columns[0].nullable:
            raise HTTPException(422, f"{key} 不能为空")
        setattr(member, key, value)
    age = compute_age(member.birth_date)
    if "birth_date" in data and (old_age is not None and old_age < 18) != (age is not None and age < 18):
        rows = await db.scalars(select(MetricRecord).where(
            MetricRecord.member_id == member_id, MetricRecord.metric_name.in_(known_metric_names()),
            MetricRecord.source_type.in_(("manual", "chat_extract")), MetricRecord.value.is_not(None)
        ))
        for row in rows:
            row.reference_lower, row.reference_upper, row.is_abnormal, row.is_critical = evaluate_metric(
                row.metric_name, row.value, age)
    await db.flush()
    await db.refresh(member)
    return _to_response(member)


@router.delete("/{member_id}")
async def delete_member(member_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    member = await _get_member_or_404(db, member_id)
    member.is_deleted = True
    member.deleted_at = datetime.now(timezone.utc)
    await db.flush()
    return {'message': 'Member soft-deleted', 'id': member_id}


async def _get_member_or_404(db: AsyncSession, member_id: int) -> FamilyMember:
    result = await db.execute(
        select(FamilyMember).where(
            FamilyMember.id == member_id,
            FamilyMember.is_deleted.is_(False),
        )
    )
    member = result.scalars().first()
    if member is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"FamilyMember {member_id} not found",
        )
    return member

def _to_response(m: FamilyMember) -> FamilyMemberResponse:
    return FamilyMemberResponse(
        id=m.id, name=m.name, gender=m.gender,
        birth_date=m.birth_date, height=m.height,
        weight=m.weight, bmi=m.bmi, blood_type=m.blood_type,
        relationship=m.member_relation,
        region=m.region, occupation=m.occupation, egfr=m.egfr,
        is_pregnant=m.is_pregnant, is_preparing_pregnancy=m.is_preparing_pregnancy,
        has_sexual_history=m.has_sexual_history, contrast_allergy=m.contrast_allergy,
        has_pacemaker=m.has_pacemaker, has_metal_implant=m.has_metal_implant,
        on_anticoagulant=m.on_anticoagulant, claustrophobia=m.claustrophobia,
        is_breastfeeding=m.is_breastfeeding, has_coagulopathy=m.has_coagulopathy,
        has_heart_failure=m.has_heart_failure,
        created_at=m.created_at, updated_at=m.updated_at,
    )


@router.get("/{member_id}/memory")
async def read_memory(member_id: int, db: AsyncSession = Depends(get_db)):
    member = await _get_member_or_404(db, member_id)
    return {"summary": member.memory_summary or ""}


@router.delete("/{member_id}/memory")
async def clear_memory(member_id: int, db: AsyncSession = Depends(get_db)):
    member = await _get_member_or_404(db, member_id)
    member.memory_summary = None
    member.memory_summary_updated_at = datetime.now(timezone.utc)
    await db.commit()
    return {"summary": ""}
