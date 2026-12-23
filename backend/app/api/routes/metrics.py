"""Health metric endpoints: manual entry and history queries."""
from __future__ import annotations

from typing import List
from datetime import datetime, timezone, timedelta
from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.utils import compute_age as _age
from app.models.family import FamilyMember
from app.models.health import MetricRecord
from app.schemas.health import MetricRecordCreate, MetricRecordResponse, MetricRecordUpdate

router = APIRouter(prefix="/members", tags=["metrics"])


def _checked_time(value):
    if not value:
        raise HTTPException(422, "测量时间不能为空")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone(timedelta(hours=8)))
    if value > datetime.now(timezone.utc):
        raise HTTPException(422, "测量时间不能晚于当前时间")
    return value


def _check_unit(name, unit):
    from app.core.reference_ranges import normalize_unit
    try:
        return normalize_unit(name, unit)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


class MetricBatch(BaseModel):
    entries: list[MetricRecordCreate] = Field(min_length=1, max_length=20)
    height: float | None = Field(None, gt=0, le=300)


class MetricEdit(MetricRecordUpdate):
    id: int


@router.post("/{member_id}/metrics/batch", response_model=list[MetricRecordResponse])
async def create_group(member_id: int, payload: MetricBatch, db: AsyncSession = Depends(get_db)):
    member = await _ensure_member(db, member_id)
    if payload.height is not None:
        member.height = payload.height
    rows = [await create_metric(member_id, entry, db) for entry in payload.entries]
    await db.commit()
    return rows


@router.put("/{member_id}/metrics/batch", response_model=list[MetricRecordResponse])
async def update_group(member_id: int, items: list[MetricEdit], db: AsyncSession = Depends(get_db)):
    await _ensure_member(db, member_id)
    if not 1 <= len(items) <= 20:
        raise HTTPException(422, "无效的记录数量")
    rows = []
    for item in items:
        row = await db.get(MetricRecord, item.id)
        if not row or row.member_id != member_id:
            raise HTTPException(404, "未找到当前成员的记录")
        changes = item.model_dump(exclude={"id"}, exclude_unset=True)
        rows.append(await update_metric(item.id, MetricRecordUpdate(**changes), db))
    await db.commit()
    return rows


async def _sync_weight(db, member_id, old_time=None, row=None):
    from app.core.reference_ranges import evaluate_metric
    member = await _ensure_member(db, member_id)
    if old_time:
        paired = (await db.execute(select(MetricRecord).where(
            MetricRecord.member_id == member_id, MetricRecord.metric_name == "bmi",
            MetricRecord.measured_at == old_time, MetricRecord.context == "自动计算"
        ))).scalars().all()
        if len(paired) == 1:
            bmi = paired[0]
            if row is None:
                await db.delete(bmi)
            elif member.height and row.value is not None:
                bmi.measured_at = row.measured_at
                bmi.value = round(row.value / (member.height / 100) ** 2, 1)
                bmi.reference_lower, bmi.reference_upper, bmi.is_abnormal, bmi.is_critical = evaluate_metric(
                    "bmi", bmi.value, _age(member.birth_date))
    await db.flush()
    member.weight = await db.scalar(select(MetricRecord.value).where(
        MetricRecord.member_id == member_id, MetricRecord.metric_name == "weight",
        MetricRecord.value.is_not(None)
    ).order_by(MetricRecord.measured_at.desc(), MetricRecord.id.desc()).limit(1))
    member.bmi = round(member.weight / (member.height / 100) ** 2, 1) if member.height and member.weight else None


@router.post(
    "/{member_id}/metrics",
    response_model=MetricRecordResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_metric(
    member_id: int,
    payload: MetricRecordCreate,
    db: AsyncSession = Depends(get_db),
) -> MetricRecord:
    member = await _ensure_member(db, member_id)
    # Force manual source on this endpoint
    data = payload.model_dump()
    data["source_type"] = "manual"

    # Normalize aliases and reject unknown metric names. Previously any string
    # was accepted, so a typo (e.g. "systolic_bp") was stored as a row that has
    # no reference range, is never flagged abnormal, and never appears in any
    # trend chart — silently unmonitored health data.
    #
    # The accepted set is the UI's fixed tabs PLUS every metric the backend can
    # actually evaluate (blood lipids have reference ranges but no input tab).
    from app.core.reference_ranges import known_metric_names
    from app.services.extraction_rules import ALLOWED_METRIC_NAMES, METRIC_NAME_ALIASES

    accepted = set(ALLOWED_METRIC_NAMES) | known_metric_names()
    metric_name = data.get("metric_name", "")
    metric_name = METRIC_NAME_ALIASES.get(metric_name, metric_name)
    if metric_name not in accepted:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"不支持的指标名称：{metric_name}。"
                f"可选：{', '.join(sorted(accepted))}"
            ),
        )
    data["metric_name"] = metric_name
    data["unit"] = _check_unit(metric_name, payload.unit)
    data["measured_at"] = _checked_time(payload.measured_at)
    data["text_value"] = None
    value = data.get("value")
    age = _age(member.birth_date)

    # 服务端统一计算参考范围与异常/危急标记：不信任客户端传入的
    # is_abnormal / is_critical，并且单侧参考范围也能正确判定（P0）。
    from app.core.reference_ranges import evaluate_metric

    lo, hi, abnormal, critical = evaluate_metric(
        metric_name,
        float(value),
        age,
    )
    data["reference_lower"] = lo
    data["reference_upper"] = hi
    data["is_abnormal"] = abnormal
    data["is_critical"] = critical

    metric = MetricRecord(member_id=member_id, **data)
    db.add(metric)
    await db.flush()
    await db.refresh(metric)
    if metric_name == "weight":
        await _sync_weight(db, member_id)

    # 功能①: 异常/危急指标自动生成复测/就医待办
    try:
        from app.services import task_service
        await task_service.handle_metric_recorded(
            db, member_id, metric.metric_name,
            metric.is_abnormal, metric.is_critical, metric.id,
        )
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("task generation failed for metric %s", metric.id)
    return metric


@router.get("/{member_id}/metrics", response_model=List[MetricRecordResponse])
async def list_metrics(
    member_id: int,
    db: AsyncSession = Depends(get_db),
    offset: int = 0,
    limit: int = 500,
    latest: bool = False,
) -> List[MetricRecord]:
    await _ensure_member(db, member_id)
    query = select(MetricRecord).where(MetricRecord.member_id == member_id)
    if latest:
        ranked = select(MetricRecord.id, func.row_number().over(
            partition_by=MetricRecord.metric_name,
            order_by=(MetricRecord.measured_at.desc(), MetricRecord.id.desc())
        ).label("position")).where(MetricRecord.member_id == member_id).subquery()
        query = query.where(MetricRecord.id.in_(select(ranked.c.id).where(ranked.c.position == 1)))
    result = await db.execute(
        query
        .order_by(MetricRecord.measured_at.desc(), MetricRecord.id.desc())
        .offset(max(0, offset)).limit(max(1, min(500, limit)))
    )
    return list(result.scalars().all())


@router.get(
    "/{member_id}/metrics/{metric_name}",
    response_model=List[MetricRecordResponse],
)
async def get_metric_history(
    member_id: int,
    metric_name: str,
    db: AsyncSession = Depends(get_db),
) -> List[MetricRecord]:
    await _ensure_member(db, member_id)
    result = await db.execute(
        select(MetricRecord)
        .where(
            MetricRecord.member_id == member_id,
            MetricRecord.metric_name == metric_name,
        )
        .order_by(MetricRecord.measured_at.desc())
    )
    return list(result.scalars().all())



@router.put(
    "/metrics/{metric_id}",
    response_model=MetricRecordResponse,
)
async def update_metric(
    metric_id: int,
    payload: MetricRecordUpdate,
    db: AsyncSession = Depends(get_db),
) -> MetricRecord:
    result = await db.execute(
        select(MetricRecord).where(MetricRecord.id == metric_id)
    )
    metric = result.scalars().first()
    if metric is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"MetricRecord {metric_id} not found",
        )
    data = payload.model_dump(exclude_unset=True)
    was_critical = metric.is_critical
    old_time = metric.measured_at
    if "measured_at" in data:
        data["measured_at"] = _checked_time(data["measured_at"])
    if "unit" in data and not metric.metric_name.startswith(("lab:", "exam:")):
        data["unit"] = _check_unit(metric.metric_name, payload.unit)
    data.pop("is_abnormal", None)
    data.pop("is_critical", None)
    # Recompute abnormal/critical from the *effective* value and bounds, using
    # the same server-side rules as create_metric so the two paths can never
    # disagree. Guard against an explicit null value (optional in the schema)
    # which previously reached the comparison and raised TypeError -> 500.
    new_value = data.get("value")
    if new_value is not None:
        data["text_value"] = None
    if new_value is None:
        new_value = metric.value
        data.pop("value", None)
    new_lower = data.get("reference_lower", metric.reference_lower)
    new_upper = data.get("reference_upper", metric.reference_upper)
    if new_value is not None and any(k in data for k in ("value", "reference_lower", "reference_upper")):
        from app.core.reference_ranges import evaluate_metric, plausible_range_error

        # The payload has no metric_name, so validate against the stored one.
        error = plausible_range_error(metric.metric_name, float(new_value))
        if error:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=error
            )
        member = await db.get(FamilyMember, metric.member_id)
        age = _age(member.birth_date) if member else None
        lo, hi, abnormal, critical = evaluate_metric(
            metric.metric_name, float(new_value), age, new_lower, new_upper
        )
        data["reference_lower"] = lo
        data["reference_upper"] = hi
        data["is_abnormal"] = abnormal
        data["is_critical"] = critical
    for key, val in data.items():
        setattr(metric, key, val)
    await db.flush()
    await db.refresh(metric)
    from app.services.task_service import dismiss_source, handle_metric_recorded
    if not metric.is_critical:
        await dismiss_source(db, metric.member_id, f"metric:{metric.id}")
    elif not was_critical:
        await handle_metric_recorded(db, metric.member_id, metric.metric_name, True, True, metric.id)
    if metric.metric_name == "weight":
        await _sync_weight(db, metric.member_id, old_time, metric)
    return metric


@router.delete(
    "/metrics/{metric_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_metric(
    metric_id: int,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(MetricRecord).where(MetricRecord.id == metric_id)
    )
    metric = result.scalars().first()
    if metric is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"MetricRecord {metric_id} not found",
        )
    from app.services.task_service import dismiss_source
    await dismiss_source(db, metric.member_id, f"metric:{metric.id}")
    await db.delete(metric)
    if metric.metric_name == "weight":
        await _sync_weight(db, metric.member_id, metric.measured_at)


async def _ensure_member(db: AsyncSession, member_id: int) -> FamilyMember:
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
