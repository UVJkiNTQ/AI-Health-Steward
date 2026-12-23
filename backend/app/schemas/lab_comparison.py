"""Response schemas for comparing repeated lab reports side by side (历次检验对比)."""
from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel


class LabReportType(BaseModel):
    """One kind of lab report the member has on file, e.g. 血常规."""

    report_name: str
    aliases: list[str]  # other spellings that were merged into report_name
    report_count: int


class LabReportColumn(BaseModel):
    """One archived report, i.e. one column of the table."""

    key: str
    # Calendar date printed on the report. A plain date on purpose: it must not
    # shift with the time zone of the server or the browser. None = not recognised.
    report_date: Optional[date]
    same_day_no: Optional[int]  # 1, 2, … when several reports carry the same date
    archived_at: datetime
    item_count: int
    selected: bool


class LabResult(BaseModel):
    """One result as archived. Exactly one of ``value`` / ``text`` is set."""

    value: Optional[float] = None
    text: Optional[str] = None  # qualitative result such as 阴性 or <0.5
    unit: Optional[str] = None
    reference_lower: Optional[float] = None
    reference_upper: Optional[float] = None
    # Judged against this report's own range; None = nothing to point out.
    flag: Optional[Literal["high", "low", "abnormal"]] = None


class LabChange(BaseModel):
    """Difference from the previous report that has this item."""

    baseline_key: str
    delta: Optional[float] = None
    percent: Optional[float] = None  # None when the previous value is not positive
    # Why no difference was calculated.
    reason: Optional[
        Literal["qualitative", "multiple", "unit_mismatch", "unit_missing"]
    ] = None


class LabCell(BaseModel):
    # Usually one entry. More when a report lists the same item several times.
    results: list[LabResult]
    change: Optional[LabChange] = None  # None = no earlier result to compare with


class LabRow(BaseModel):
    name: str
    aliases: list[str]
    unit: Optional[str]  # shared by the whole row; None when absent or inconsistent
    unit_consistent: bool
    cells: dict[str, LabCell]  # by LabReportColumn.key; a missing key = not tested


class LabComparison(BaseModel):
    report_name: str
    aliases: list[str]
    reports: list[LabReportColumn]  # every report of this type, oldest first
    rows: list[LabRow]  # computed from the selected reports only
