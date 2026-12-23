"""Compare a member's repeated lab reports side by side (历次检验对比)."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.family import FamilyMember
from app.models.health import MetricRecord, ReportRecord
from app.schemas.lab_comparison import LabComparison, LabReportType
from app.services.lab_comparison import (
    ReportNotes,
    build_comparison,
    has_result,
    list_report_types,
    read_report_records,
)

router = APIRouter(prefix="/members", tags=["lab-comparison"])


async def _ensure_member(db: AsyncSession, member_id: int) -> None:
    r = await db.execute(
        select(FamilyMember.id).where(FamilyMember.id == member_id, FamilyMember.is_deleted.is_(False))
    )
    if r.scalars().first() is None:
        raise HTTPException(status_code=404, detail=f"FamilyMember {member_id} not found")


async def _load_lab_results(
    db: AsyncSession, member_id: int
) -> tuple[list[MetricRecord], dict[datetime, ReportNotes]]:
    """The member's lab results and the notes on the reports they came from."""
    records = await db.execute(
        select(MetricRecord)
        .where(MetricRecord.member_id == member_id, MetricRecord.metric_name.like("lab:%"))
        .order_by(MetricRecord.id)
    )
    reports = await db.execute(
        select(ReportRecord.updated_at, ReportRecord.confirmed_extraction).where(
            ReportRecord.member_id == member_id, ReportRecord.status == "archived"
        )
    )
    notes = read_report_records(reports.all())
    return [r for r in records.scalars().all() if has_result(r, notes)], notes


@router.get("/{member_id}/lab-comparison/types", response_model=list[LabReportType])
async def list_lab_report_types(
    member_id: int,
    db: AsyncSession = Depends(get_db),
) -> list[LabReportType]:
    """Lab report types on file with the number of reports of each."""
    await _ensure_member(db, member_id)
    records, _ = await _load_lab_results(db, member_id)
    return list_report_types(records)


@router.get("/{member_id}/lab-comparison", response_model=LabComparison)
async def compare_lab_reports(
    member_id: int,
    report_name: str = Query(description="检验类型，如 血常规"),
    report_keys: Optional[list[str]] = Query(
        default=None, description="参与对比的报告（reports[].key），不传则为全部"
    ),
    db: AsyncSession = Depends(get_db),
) -> LabComparison:
    """All reports of one type as a table: items by report date."""
    await _ensure_member(db, member_id)
    records, notes = await _load_lab_results(db, member_id)
    return build_comparison(records, report_name, notes, report_keys)
