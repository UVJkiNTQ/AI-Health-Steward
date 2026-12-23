"""Report management: upload → extract → confirm with state machine."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import logging
from datetime import datetime, timezone, timedelta
import math
import re
from typing import Any, List, Optional

from sqlalchemy.orm.exc import StaleDataError
from app.core.security import rate_limited
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings, settings
from app.core.database import get_db
from app.core.utils import compute_age
from app.models.family import FamilyMember
from app.models.health import MetricRecord, Diagnosis, Medication, ReportRecord
from app.prompts import EXTRACT_PROMPT
from app.services.image_utils import extract_pages
from app.providers.router import ModelRouter, get_model_router
from app.services.extraction_rules import ALLOWED_METRIC_NAMES, normalize_extraction

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/members", tags=["reports"])

MAX_FILE_SIZE = 20 * 1024 * 1024
MAX_TOTAL_REDACTED_SIZE = 50 * 1024 * 1024
ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
ALLOWED_REDACTED_TYPES = {"image/jpeg", "image/png", "image/webp"}

UPLOAD_DIR = Path(settings.UPLOAD_DIR)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


EXT_MAP = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "application/pdf": ".pdf"}

# ReportRecord.file_name is String(256); keep a margin for the stored relative path.
_MAX_FILENAME_LEN = 200


def _safe_filename(raw: str | None) -> str:
    """Normalize a client-supplied upload filename to a bare basename.

    Security (path traversal): the raw ``UploadFile.filename`` is fully
    attacker-controlled. Taking ``Path(...).name`` discards every directory
    component, so values such as ``../../.env`` or ``..\\..\\x`` can never be
    used as a path. Empty / relative-only names fall back to "unknown".
    """
    # Treat Windows separators as separators too, then take the last segment.
    name = Path((raw or "").replace("\\", "/")).name
    # Drop NUL and other control characters that some filesystems reject.
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    if not name or name in {".", ".."}:
        return "unknown"
    if len(name) > _MAX_FILENAME_LEN:
        suffix = Path(name).suffix[:16]
        name = Path(name).stem[: _MAX_FILENAME_LEN - len(suffix)] + suffix
    return name


def _structured_root() -> Path:
    """USERDATA_DIR resolved dynamically, used as the containment boundary."""
    return Path(get_settings().USERDATA_DIR).resolve()


def _resolve_upload_dir() -> Path:
    """Return current UPLOAD_DIR, falling back to module UPLOAD_DIR if monkeypatched."""
    configured = Path(get_settings().UPLOAD_DIR)
    default_dir = Path(__file__).resolve().parents[2] / "uploads"
    if UPLOAD_DIR != default_dir:
        return UPLOAD_DIR
    return configured


def _oversize_error() -> HTTPException:
    return HTTPException(status_code=413, detail="文件过大，请上传 20MB 以内的文件")


def _read_upload_capped(file: UploadFile, max_size: int = MAX_FILE_SIZE) -> bytes:
    """Read an upload without ever buffering more than max_size in memory.

    Starlette spools the body to a temp file, but ``.read()`` with no argument
    still pulls the whole payload into RAM — so a multi-GB upload could exhaust
    memory before the size check ran. Reading in chunks lets us abort as soon
    as the limit is crossed.
    """
    declared = getattr(file, "size", None)
    if declared is not None and declared > max_size:
        raise _oversize_error()
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = file.file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_size:
            raise _oversize_error()
        chunks.append(chunk)
    return b"".join(chunks)


def _read_redacted_uploads(redacted_files: list[UploadFile]) -> list[tuple[bytes, str]]:
    """Validate and read client-redacted page images (JPEG/PNG/WebP only)."""
    pages: list[tuple[bytes, str]] = []
    total_size = 0
    for rf in redacted_files:
        mime = rf.content_type or "application/octet-stream"
        if mime not in ALLOWED_REDACTED_TYPES:
            raise HTTPException(
                status_code=415,
                detail=f"脱敏图片类型不支持: {mime}，仅支持 JPG/PNG/WebP",
            )
        remaining = MAX_TOTAL_REDACTED_SIZE - total_size
        if remaining <= 0:
            raise HTTPException(status_code=413, detail="脱敏图片总大小超过 50MB 限制")
        data = _read_upload_capped(rf, max_size=min(MAX_FILE_SIZE, remaining))
        total_size += len(data)
        pages.append((data, mime))
    return pages


def _resolve_file_path(record: ReportRecord) -> Path:
    """Find a report's file on disk — try structured path (file_name) then legacy (id.ext).

    Security: the structured path derived from ``file_name`` is resolved and
    checked to stay inside USERDATA_DIR. Previously a crafted ``file_name``
    (e.g. ``../.env``) was joined directly onto USERDATA_DIR, which allowed
    arbitrary file reads through the download endpoint and arbitrary file
    moves during relocation.
    """
    if record.file_name and "/" in record.file_name:
        root = _structured_root()
        candidate = (root / record.file_name).resolve()
        if candidate.is_file() and candidate.is_relative_to(root):
            return candidate
    ext = EXT_MAP.get(record.file_type, ".bin")
    legacy = (_resolve_upload_dir() / f"{record.id}{ext}").resolve()
    if legacy.is_file() and legacy.is_relative_to(_resolve_upload_dir().resolve()):
        return legacy
    # Fallback for chat uploads previously staged directly in USERDATA_DIR root.
    userdata_legacy = (_structured_root() / f"{record.id}{ext}").resolve()
    if userdata_legacy.is_file() and userdata_legacy.is_relative_to(_structured_root()):
        return userdata_legacy
    raise FileNotFoundError(f"Report file not found for record {record.id}")


async def _relocate_to_structured(db, record: ReportRecord, member: FamilyMember) -> None:
    """Move a report file from legacy path to structured member/year/month path."""
    from app.services.file_storage import build_file_path
    ext = EXT_MAP.get(record.file_type, ".bin")
    old_path = _resolve_file_path(record)
    if not old_path.exists():
        return
    report_date = record.report_date
    new_path = build_file_path(
        member_name=member.name,
        report_type=record.report_type,
        report_date=report_date,
        ext=ext,
        member_id=member.id,
    )
    if not new_path.resolve().is_relative_to(_structured_root()):
        raise ValueError("报告目录越界")
    if new_path == old_path:
        return
    if new_path.exists():
        new_path = new_path.with_name(f"{new_path.stem}_{record.id}{new_path.suffix}")
    import shutil
    # Keep the upload reachable until the archive transaction commits.
    with old_path.open("rb") as source, new_path.open("xb") as dest:
        shutil.copyfileobj(source, dest)
    new_path.chmod(0o600)
    try:
        rel = new_path.relative_to(_structured_root())
        record.file_name = rel.as_posix()
    except ValueError:
        record.file_name = new_path.name


# ---- Schemas ----

BEIJING = timezone(timedelta(hours=8))


class ReportValue(BaseModel):
    reference_text: Optional[str] = None
    measured_at: Optional[str] = None
    is_critical: bool = False

    @field_validator("value", "value_num", mode="before", check_fields=False)
    @classmethod
    def scalar_only(cls, raw):
        if isinstance(raw, bool) or isinstance(raw, (list, dict)):
            return None
        return raw

    @field_validator("reference_lower", "reference_upper", mode="before", check_fields=False)
    @classmethod
    def parse_bound(cls, raw):
        try:
            number = float(raw)
            return number if math.isfinite(number) else None
        except (TypeError, ValueError):
            return None

    @field_validator("is_abnormal", "is_critical", mode="before", check_fields=False)
    @classmethod
    def default_flag(cls, raw):
        return False if raw is None else raw


class MetricItem(ReportValue):
    metric_name: str
    label: str = ""
    value: Any = None
    unit: Optional[str] = Field(None, max_length=32)
    reference_lower: Optional[float] = None
    reference_upper: Optional[float] = None
    is_abnormal: bool = False

class DiagnosisItem(BaseModel):
    disease_name: str = Field(min_length=1, max_length=128)
    severity: Optional[str] = None
    diagnosed_date: Optional[str] = None

class MedicationItem(BaseModel):
    drug_name: str = Field(min_length=1, max_length=128)
    dosage: str = Field(max_length=64)
    frequency: str = Field(max_length=64)

class LabTestItem(ReportValue):
    report_name: str
    test_name: str
    value: Any = None
    unit: Optional[str] = Field(None, max_length=32)
    reference_lower: Optional[float] = None
    reference_upper: Optional[float] = None
    is_abnormal: bool = False

class ExamFindingItem(ReportValue):
    finding_category: str
    finding_desc: str
    reference_lower: Optional[float] = None
    reference_upper: Optional[float] = None
    value_num: Optional[Any] = None
    unit: Optional[str] = Field(None, max_length=32)
    conclusion: Optional[str] = None
    is_abnormal: bool = False

class ExtractionResult(BaseModel):
    patient_name: Optional[str] = None
    report_type: Optional[str] = None
    report_date: Optional[str] = None
    metrics: List[MetricItem] = []
    diagnoses: List[DiagnosisItem] = []
    medications: List[MedicationItem] = []
    lab_tests: List[LabTestItem] = []
    exam_findings: List[ExamFindingItem] = []
    summary: Optional[str] = None

class ConfirmRequest(BaseModel):
    extraction: ExtractionResult
    keep_metric_indices: Optional[List[int]] = None
    keep_diagnosis_indices: Optional[List[int]] = None
    keep_medication_indices: Optional[List[int]] = None
    keep_lab_test_indices: Optional[List[int]] = None
    keep_exam_finding_indices: Optional[List[int]] = None

class ConfirmResponse(BaseModel):
    saved_metrics: int
    saved_diagnoses: int
    saved_medications: int
    saved_lab_tests: int
    saved_exam_findings: int

class ReportRecordResponse(BaseModel):
    id: int
    member_id: int
    file_name: str
    file_type: str
    file_size: int
    source: str
    status: str
    extraction: Optional[ExtractionResult] = None
    report_type: Optional[str] = None
    report_date: Optional[str] = None
    summary: Optional[str] = None
    patient_name: Optional[str] = None
    saved_metrics: int = 0
    saved_diagnoses: int = 0
    saved_medications: int = 0
    saved_lab_tests: int = 0
    saved_exam_findings: int = 0
    created_at: str
    updated_at: str


async def _ensure_member(db: AsyncSession, member_id: int) -> None:
    r = await db.execute(
        select(FamilyMember.id).where(FamilyMember.id == member_id, FamilyMember.is_deleted.is_(False))
    )
    if r.scalars().first() is None:
        raise HTTPException(status_code=404, detail=f"FamilyMember {member_id} not found")


def _report_to_response(r: ReportRecord) -> ReportRecordResponse:
    extraction = None
    raw = (r.confirmed_extraction or r.extraction) if r.status == "archived" else r.extraction
    if raw:
        try:
            extraction = ExtractionResult(**normalize_extraction(json.loads(raw)))
        except Exception:
            logger.warning("Failed to parse extraction JSON for report %s", r.id)
            extraction = None
    return ReportRecordResponse(
        id=r.id,
        member_id=r.member_id,
        file_name=r.file_name,
        file_type=r.file_type,
        file_size=r.file_size,
        source=r.source,
        status=r.status,
        extraction=extraction,
        report_type=r.report_type,
        report_date=r.report_date.isoformat() if r.report_date else None,
        summary=r.summary,
        patient_name=r.patient_name,
        saved_metrics=r.saved_metrics,
        saved_diagnoses=r.saved_diagnoses,
        saved_medications=r.saved_medications,
        saved_lab_tests=r.saved_lab_tests,
        saved_exam_findings=r.saved_exam_findings,
        created_at=r.created_at.isoformat() if r.created_at else "",
        updated_at=r.updated_at.isoformat() if r.updated_at else "",
    )


def _stale(stamp) -> bool:
    if isinstance(stamp, str):
        stamp = datetime.fromisoformat(stamp) if stamp else None
    if not stamp:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - stamp > timedelta(minutes=15)


def _guard_extraction(record):
    if record.status == "extracting" and not _stale(record.updated_at):
        raise HTTPException(409, "报告正在解析，请稍后重试")


# ---- Endpoints ----

@router.get("/{member_id}/reports", response_model=list[ReportRecordResponse])
async def list_reports(
    member_id: int,
    db: AsyncSession = Depends(get_db),
) -> list[ReportRecordResponse]:
    """List all report records for a member, newest first."""
    await _ensure_member(db, member_id)
    r = await db.execute(
        select(ReportRecord)
        .where(ReportRecord.member_id == member_id)
        .order_by(ReportRecord.created_at.desc())
    )
    results = [_report_to_response(row) for row in r.scalars().all()]
    for report in results:
        if report.status == "extracting" and _stale(report.updated_at):
            report.status = "rejected"
    return results


@router.post("/{member_id}/reports/upload", dependencies=[Depends(rate_limited("reports", 10))], response_model=ReportRecordResponse)
async def upload_report(
    member_id: int,
    source: str = "report_page",
    file: UploadFile = File(...),
    redacted_files: list[UploadFile] = File(default=[]),
    model_router: ModelRouter = Depends(get_model_router),
    db: AsyncSession = Depends(get_db),
) -> ReportRecordResponse:
    """Upload a report file, create record, run AI extraction, return result.

    When ``redacted_files`` are provided, the original ``file`` is stored only
    on local disk for archival/preview while ONLY the redacted images are sent
    to the multimodal LLM (including on subsequent retry calls).
    """
    await _ensure_member(db, member_id)

    # Cheap validations first: type before reading any bytes into memory.
    mime = file.content_type or "application/octet-stream"
    if mime not in ALLOWED_TYPES:
        raise HTTPException(status_code=415, detail=f"不支持的文件类型: {mime}，仅支持 JPG/PNG/WebP/PDF")
    content = _read_upload_capped(file)
    size = len(content)
    redacted_pages = _read_redacted_uploads(redacted_files) if redacted_files else []

    # Create report record first to get id
    is_redacted = bool(redacted_pages)
    record = ReportRecord(
        member_id=member_id,
        file_name=_safe_filename(file.filename),
        content_digest=hashlib.sha256(content).hexdigest(),
        file_type=mime,
        file_size=size,
        source=source,
        status="extracting",
        is_redacted=is_redacted,
    )
    db.add(record)
    await db.flush()
    # P0-2: commit immediately so the extracting record is visible in DB.
    await db.commit()

    # Save original file to disk using record.id
    ext = EXT_MAP.get(mime, ".bin")
    upload_dir = _resolve_upload_dir()
    upload_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    file_path = upload_dir / f"{record.id}{ext}"
    file_path.write_bytes(content)
    file_path.chmod(0o600)

    # Build data_urls for AI extraction — never send the unredacted original
    # when redacted pages were supplied.
    import asyncio

    from app.services.file_storage import load_redacted_data_urls, save_redacted_pages
    from app.services.image_utils import (
        prepare_for_multimodal_async,
    )
    try:
        if redacted_pages:
            await asyncio.to_thread(save_redacted_pages, record.id, redacted_pages)
            data_urls = await asyncio.to_thread(load_redacted_data_urls, record.id) or []
        else:
            # P0-1: use async version to avoid blocking the event loop.
            data_urls = await prepare_for_multimodal_async(content, mime)

        # Run extraction
        provider = model_router.get_multimodal_provider()
        # Fetch existing lab report_name tabs and exam category tabs for this member
        existing_result = await db.execute(
            select(MetricRecord.metric_name).where(
                MetricRecord.member_id == member_id,
                MetricRecord.metric_name.like('lab:%') | MetricRecord.metric_name.like('exam:%'),
            ).distinct()
        )
        existing_names = [r[0] for r in existing_result.all()]
        existing_lab_reports = sorted({n.split(':', 2)[1] for n in existing_names if n.startswith('lab:') and len(n.split(':')) >= 3})
        existing_exam_cats = sorted({n.split(':', 2)[1] for n in existing_names if n.startswith('exam:') and len(n.split(':')) >= 3})

        tabs_hint = f"\n已有检验报告标签：{existing_lab_reports}" if existing_lab_reports else "\n已有检验报告标签：无"
        tabs_hint += f"\n已有检查分类标签：{existing_exam_cats}" if existing_exam_cats else "\n已有检查分类标签：无"
        tabs_hint += "\n重要：report_name 和 finding_category 必须优先复用已有标签，仅当无法匹配时才新建简短标准名。"

        if is_redacted:
            # Privacy: never leak family member names to external multimodal LLMs when redacted.
            prompt = (
                EXTRACT_PROMPT
                + f"\n\n图片为用户提供的上传副本，可能仍有隐私信息，patient_name 请返回 null。\n当前选中的成员ID：{member_id}{tabs_hint}"
            )
        else:
            prompt = EXTRACT_PROMPT + tabs_hint

        data = await extract_pages(provider, prompt, data_urls, record.id)
        ext = ExtractionResult(**data)

        record.extraction = json.dumps(data, ensure_ascii=False)
        record.report_type = ext.report_type[:128] if ext.report_type else None
        record.report_date = _parse_optional_date(ext.report_date)
        record.summary = ext.summary
        record.patient_name = None if is_redacted else (ext.patient_name[:64] if ext.patient_name else None)
        record.status = "pending"
        await db.flush()
        await db.commit()
        await db.refresh(record)
        return _report_to_response(record)
    except (HTTPException, StaleDataError):
        raise
    except Exception as e:
        logger.error("Unexpected error during report %s extraction: %s", record.id, type(e).__name__)
        record.status = "rejected"
        await db.flush()
        await db.commit()
        raise HTTPException(status_code=500, detail="报告部分或全部页面解析失败，请重试")


@router.get("/{member_id}/reports/{report_id}", response_model=ReportRecordResponse)
async def get_report(
    member_id: int,
    report_id: int,
    db: AsyncSession = Depends(get_db),
) -> ReportRecordResponse:
    """Get a single report record with extraction details."""
    await _ensure_member(db, member_id)
    r = await db.execute(
        select(ReportRecord).where(
            ReportRecord.id == report_id,
            ReportRecord.member_id == member_id,
        )
    )
    record = r.scalars().first()
    if not record:
        raise HTTPException(status_code=404, detail="报告不存在")
    return _report_to_response(record)


def _pick_items(items: list, indices: Optional[List[int]]) -> list:
    """Select items by user-chosen indices, ignoring malformed indices.

    Negative indices previously slipped through ``i < len(items)`` and silently
    selected from the end of the list (or raised IndexError -> 500).
    """
    if indices is None:
        return items
    return [items[i] for i in dict.fromkeys(indices) if isinstance(i, int) and 0 <= i < len(items)]


def _parse_optional_date(raw: Optional[str]):
    """Parse an AI-supplied date, returning None instead of raising.

    Report dates come from the model and may be formatted in ways
    ``datetime.fromisoformat`` rejects (e.g. "2024/05/01" or "2024年7月26日").
    A malformed value must not fail the whole archival.
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        raw = re.sub(r"^(\d{4})[年/.-](\d{1,2})[月/.-](\d{1,2})日?",
                     lambda m: "%04d-%02d-%02d" % tuple(map(int, m.groups())), raw.strip())
        dt = datetime.fromisoformat(raw)
        return dt.astimezone(BEIJING) if dt.tzinfo else dt.replace(tzinfo=BEIJING)
    except (ValueError, TypeError):
        return None


def _build_report_metric(
    member_id: int,
    metric_name: str,
    value: Any,
    unit: Optional[str],
    explicit_lower: Optional[float],
    explicit_upper: Optional[float],
    ai_is_abnormal: bool,
    age: Optional[int],
    measured_at: datetime,
    context: Optional[str],
) -> MetricRecord:
    """Build a MetricRecord using server-side reference-range rules.

    This is the key fix for the report-archival path: previously the row was
    written with whatever ``reference_lower`` / ``reference_upper`` /
    ``is_abnormal`` the model returned, and ``is_critical`` was never set at all.
    A report containing a systolic pressure of 205 therefore landed as "normal"
    and never produced a critical alert or a follow-up task.
    """
    from app.core.reference_ranges import evaluate_metric, plausible_range_error

    from app.core.reference_ranges import normalize_unit
    try:
        unit = normalize_unit(metric_name, unit)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    try:
        numeric_value = float(value) if not isinstance(value, bool) else None
        if numeric_value is not None and not math.isfinite(numeric_value):
            numeric_value = None
    except (TypeError, ValueError, OverflowError):
        numeric_value = None

    if explicit_lower is not None and explicit_upper is not None and explicit_lower > explicit_upper:
        raise HTTPException(422, "参考范围上下限颠倒，请核对")
    if numeric_value is None:
        lower, upper = explicit_lower, explicit_upper
        text_value = str(value).strip() if value is not None else None
        abnormal, critical = bool(ai_is_abnormal), False
    else:
        text_value = None
        lower, upper, abnormal, critical = evaluate_metric(
            metric_name, numeric_value, age, explicit_lower, explicit_upper
        )
        if plausible_range_error(metric_name, numeric_value):
            abnormal, critical = True, False
        if metric_name.startswith(("lab:", "exam:")):
            abnormal = abnormal or ai_is_abnormal

    return MetricRecord(
        member_id=member_id,
        metric_name=metric_name,
        value=numeric_value,
        text_value=text_value,
        unit=unit,
        reference_lower=lower,
        reference_upper=upper,
        is_abnormal=abnormal,
        is_critical=critical,
        measured_at=measured_at,
        source_type="report",
        context=context,
    )


@router.post("/{member_id}/reports/{report_id}/confirm", response_model=ConfirmResponse)
async def confirm_report(
    member_id: int,
    report_id: int,
    payload: ConfirmRequest,
    db: AsyncSession = Depends(get_db),
) -> ConfirmResponse:
    """Save confirmed extraction results to health records, update report status."""
    await _ensure_member(db, member_id)
    r = await db.execute(
        select(ReportRecord)
        .where(
            ReportRecord.id == report_id,
            ReportRecord.member_id == member_id,
        )
        .with_for_update()
    )
    record = r.scalars().first()
    if not record:
        raise HTTPException(status_code=404, detail="报告不存在")

    ext = payload.extraction
    # State machine guard: only a report whose extraction finished and awaits
    # human review may be archived. This also makes confirm idempotent — a
    # repeated call now returns 409 instead of duplicating every metric,
    # diagnosis and medication (which silently doubled health records).
    if record.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"当前状态 {record.status} 不可入档，仅待确认（pending）的报告可入档",
        )

    if getattr(record, "content_digest", None):
        await db.execute(select(FamilyMember.id).where(FamilyMember.id == member_id).with_for_update())
        duplicate = await db.scalar(select(ReportRecord.id).where(
            ReportRecord.member_id == member_id, ReportRecord.status == "archived",
            ReportRecord.content_digest == record.content_digest
        ).limit(1))
        if duplicate:
            raise HTTPException(409, "该成员已归档相同文件，请查看原报告")
    report_dt = _parse_optional_date(ext.report_date)
    if report_dt is None or report_dt.date() > datetime.now(BEIJING).date():
        raise HTTPException(422, "请核对并填写有效的报告日期，不能晚于今天")

    def measurement_time(item):
        if not item.measured_at:
            return report_dt
        raw_time = item.measured_at.strip()
        if re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", raw_time):
            raw_time = report_dt.date().isoformat() + "T" + raw_time.zfill(5 if raw_time.count(":") == 1 else 8)
        stamp = _parse_optional_date(raw_time)
        if stamp is None or stamp > datetime.now(BEIJING):
            raise HTTPException(422, "测量时间无效或晚于当前时间，请核对")
        return stamp

    # Filter by user selection
    metrics = _pick_items(ext.metrics, payload.keep_metric_indices)
    metrics = [m for m in metrics if m.metric_name in ALLOWED_METRIC_NAMES]
    diagnoses = _pick_items(ext.diagnoses, payload.keep_diagnosis_indices)
    medications = _pick_items(ext.medications, payload.keep_medication_indices)
    lab_tests = _pick_items(ext.lab_tests, payload.keep_lab_test_indices)
    exam_findings = _pick_items(ext.exam_findings, payload.keep_exam_finding_indices)

    if (any(d.disease_name == "未识别" for d in diagnoses)
            or any("未识别" in (m.drug_name, m.dosage, m.frequency) for m in medications)
            or any(lab.test_name == "未识别" for lab in lab_tests)
            or any(item.finding_desc == "未识别" for item in exam_findings)):
        raise HTTPException(422, "部分勾选项目缺少名称或用药信息，请取消勾选后单独核对")
    member = await db.get(FamilyMember, member_id)
    patient = (record.patient_name or ext.patient_name or "").strip()
    if patient and member and patient != member.name.strip():
        raise HTTPException(409, "报告姓名与所选成员不符，请核对成员后重新上传")
    age = compute_age(member.birth_date) if member else None

    saved_metrics = 0
    for m in metrics:
        row = _build_report_metric(
            member_id=member_id,
            metric_name=m.metric_name,
            value=m.value,
            unit=m.unit,
            explicit_lower=m.reference_lower,
            explicit_upper=m.reference_upper,
            ai_is_abnormal=m.is_abnormal,
            age=age,
            measured_at=measurement_time(m),
            context=ext.report_type or "报告",
        )
        db.add(row)
        await db.flush()  # need the id for auto-generated follow-up tasks
        saved_metrics += 1
        # Auto-task hook (same behaviour as manual metric entry): only critical
        # values raise an immediate "seek care / re-test" to-do.
        if row.is_critical:
            try:
                from app.services import task_service

                await task_service.handle_metric_recorded(
                    db, member_id, row.metric_name, row.is_abnormal, row.is_critical, row.id
                )
            except Exception:  # noqa: BLE001
                logger.error("task generation failed for report metric %s", row.id)

    if any(item.metric_name == "weight" for item in metrics):
        from app.api.routes.metrics import _sync_weight
        await _sync_weight(db, member_id)

    saved_diagnoses = 0
    for d in diagnoses:
        obj = Diagnosis(
            member_id=member_id,
            disease_name=d.disease_name,
            severity=d.severity,
            diagnosed_date=(
                dt.date() if (dt := _parse_optional_date(d.diagnosed_date)) else None
            ),
            status="active",
        )
        db.add(obj)
        await db.flush()
        saved_diagnoses += 1
        try:
            from app.services import task_service

            await task_service.handle_diagnosis_added(
                db, member_id, obj.disease_name, obj.id, obj.status
            )
        except Exception:  # noqa: BLE001
            logger.error("task generation failed for report diagnosis %s", obj.id)

    saved_medications = 0
    report_date_value = _parse_optional_date(ext.report_date)
    for med in medications:
        obj = Medication(
            member_id=member_id,
            drug_name=med.drug_name,
            dosage=med.dosage,
            frequency=med.frequency,
            start_date=report_date_value.date() if report_date_value else None,
        )
        db.add(obj)
        await db.flush()
        saved_medications += 1
        try:
            from app.services import task_service

            await task_service.handle_medication_added(
                db, member_id, obj.drug_name, obj.id, obj.end_date
            )
        except Exception:  # noqa: BLE001
            logger.error("task generation failed for report medication %s", obj.id)

    for item in [*lab_tests, *exam_findings]:
        lab = isinstance(item, LabTestItem)
        # Keep raw labels in confirmed_extraction. Escape the group separator in the legacy key.
        group = (item.report_name if lab else item.finding_category).replace(":", "：")
        name = (f"lab:{group}:{item.test_name}" if lab
                else f"exam:{group}:{item.finding_desc}")
        row = _build_report_metric(
            member_id, name, item.value if lab else (
                item.value_num if item.value_num is not None else item.conclusion
            ), item.unit, getattr(item, "reference_lower", None), getattr(item, "reference_upper", None),
            item.is_abnormal, age, measurement_time(item),
            item.report_name if lab else item.conclusion,
        )
        if item.is_critical:
            row.is_critical = row.is_abnormal = True
        db.add(row)
        if row.is_critical:
            from app.services import task_service
            await db.flush()
            await task_service.handle_metric_recorded(db, member_id, name, True, True, row.id)

    saved_lab_tests = len(lab_tests)
    saved_exam_findings = len(exam_findings)
    confirmed = ext.model_copy(update=dict(metrics=metrics, diagnoses=diagnoses,
        medications=medications, lab_tests=lab_tests, exam_findings=exam_findings))
    if any(indices is not None and set(indices) != set(range(len(items))) for indices, items in (
        (payload.keep_metric_indices, ext.metrics), (payload.keep_diagnosis_indices, ext.diagnoses),
        (payload.keep_medication_indices, ext.medications), (payload.keep_lab_test_indices, ext.lab_tests),
        (payload.keep_exam_finding_indices, ext.exam_findings),
    )):
        confirmed.summary = None
        record.summary = None
    record.confirmed_extraction = confirmed.model_dump_json()
    record.status = "archived"
    record.saved_metrics = saved_metrics
    record.saved_diagnoses = saved_diagnoses
    record.saved_medications = saved_medications
    record.saved_lab_tests = saved_lab_tests
    record.saved_exam_findings = saved_exam_findings

    # Update report metadata from extraction for file naming
    record.report_type = ext.report_type[:128] if ext.report_type else record.report_type
    record.report_date = report_dt if ext.report_date else record.report_date

    original = None
    # Move file to structured path: member_name/year/month/report_name_date.ext
    try:
        member = await db.get(FamilyMember, member_id)
        if member:
            candidate = _resolve_file_path(record)
            await _relocate_to_structured(db, record, member)
            if candidate != _resolve_file_path(record):
                original = candidate
            # Sync summary .md files into the member's folder
            from app.services.file_storage import sync_summary_files
            await sync_summary_files(db, member_id)
    except Exception as e:
        logger.warning("Failed to relocate file for report %s: %s", record.id, type(e).__name__)

    await db.flush()

    # Generate embedding for RAG. Wrapped in a SAVEPOINT: a failure inside
    # (e.g. a chunk flush rejected by the DB) used to poison the outer
    # transaction, so the following commit raised PendingRollbackError and threw
    # away every record this request had just archived — while the report file
    # had already been moved aside, leaving it unreachable.
    try:
        from app.services.rag import generate_and_store_embedding

        async with db.begin_nested():
            await generate_and_store_embedding(
                db, member_id, record, confirmed.model_dump()
            )
    except Exception as e:
        logger.warning("Embedding generation failed for report %s: %s", record.id, type(e).__name__)

    await db.commit()
    if original:
        try:
            original.unlink(missing_ok=True)
        except OSError:
            logger.warning("Archived original retained for report %s", record.id)
    return ConfirmResponse(
        saved_metrics=saved_metrics,
        saved_diagnoses=saved_diagnoses,
        saved_medications=saved_medications,
        saved_lab_tests=saved_lab_tests,
        saved_exam_findings=saved_exam_findings,
    )



@router.get("/{member_id}/reports/{report_id}/file")
async def get_report_file(
    member_id: int,
    report_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Serve the original uploaded file for thumbnail/preview."""
    result = await db.execute(
        select(ReportRecord).where(
            ReportRecord.id == report_id,
            ReportRecord.member_id == member_id,
        )
    )
    r = result.scalar_one_or_none()
    if not r:
        raise HTTPException(status_code=404, detail="报告不存在")
    # Find file on disk (structured path or legacy)
    try:
        file_path = _resolve_file_path(r)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="文件未找到")
    from fastapi.responses import FileResponse
    return FileResponse(path=str(file_path), media_type=r.file_type, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.delete("/{member_id}/reports/{report_id}")
async def delete_report(
    member_id: int,
    report_id: int,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a report record (and its stored extraction). Does NOT delete archived health data."""
    await _ensure_member(db, member_id)
    r = await db.execute(
        select(ReportRecord)
        .where(
            ReportRecord.id == report_id,
            ReportRecord.member_id == member_id,
        )
        .with_for_update()
    )
    record = r.scalars().first()
    if not record:
        raise HTTPException(status_code=404, detail="报告不存在")
    _guard_extraction(record)
    from app.services.file_storage import delete_redacted_pages
    delete_redacted_pages(record.id)
    try:
        orig_path = _resolve_file_path(record)
        orig_path.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    await db.delete(record)
    await db.commit()
    return {"ok": True}


@router.post("/{member_id}/reports/{report_id}/retry", dependencies=[Depends(rate_limited("reports", 10))], response_model=ReportRecordResponse)
async def retry_extraction(
    member_id: int,
    report_id: int,
    model_router: ModelRouter = Depends(get_model_router),
    db: AsyncSession = Depends(get_db),
) -> ReportRecordResponse:
    """Re-run AI extraction for a rejected/failed report."""
    await _ensure_member(db, member_id)
    r = await db.execute(
        select(ReportRecord)
        .where(
            ReportRecord.id == report_id,
            ReportRecord.member_id == member_id,
        )
        .with_for_update()
    )
    record = r.scalars().first()
    if not record:
        raise HTTPException(status_code=404, detail="报告不存在")
    _guard_extraction(record)
    # "extracting" is included so a record orphaned by a crashed/failed request
    # can be recovered instead of being stuck in "解析中" forever.
    if record.status not in ("rejected", "cancelled", "uploaded", "extracting"):
        raise HTTPException(status_code=400, detail=f"当前状态 {record.status} 不可重试")

    import asyncio

    from app.services.file_storage import load_redacted_data_urls
    from app.services.image_utils import prepare_for_multimodal_async

    # Prefer saved redacted pages so retries never leak the unredacted original.
    redacted_urls = await asyncio.to_thread(load_redacted_data_urls, record.id)
    is_redacted = bool(getattr(record, "is_redacted", False)) or bool(redacted_urls)
    if redacted_urls:
        content = None
        data_urls = redacted_urls
    elif getattr(record, "is_redacted", False):
        raise HTTPException(
            status_code=409,
            detail="脱敏图片已缺失，为保护隐私拒绝发送原件，请重新上传并打码",
        )
    else:
        try:
            file_path = _resolve_file_path(record)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="原始文件未找到")
        content = file_path.read_bytes()

    record.status = "extracting"
    record.updated_at = datetime.now(timezone.utc)
    record.extraction = None
    await db.flush()
    await db.commit()  # P0-2: commit before long extraction

    try:
        if content is not None:
            data_urls = await prepare_for_multimodal_async(content, record.file_type)

        provider = model_router.get_multimodal_provider()
        existing_result = await db.execute(
            select(MetricRecord.metric_name).where(
                MetricRecord.member_id == member_id,
                MetricRecord.metric_name.like('lab:%') | MetricRecord.metric_name.like('exam:%'),
            ).distinct()
        )
        existing_names = [r2[0] for r2 in existing_result.all()]
        existing_lab_reports = sorted({n.split(':', 2)[1] for n in existing_names if n.startswith('lab:') and len(n.split(':')) >= 3})
        existing_exam_cats = sorted({n.split(':', 2)[1] for n in existing_names if n.startswith('exam:') and len(n.split(':')) >= 3})
        tabs_hint = f"\n已有检验报告标签：{existing_lab_reports}" if existing_lab_reports else "\n已有检验报告标签：无"
        tabs_hint += f"\n已有检查分类标签：{existing_exam_cats}" if existing_exam_cats else "\n已有检查分类标签：无"
        tabs_hint += "\n重要：report_name 和 finding_category 必须优先复用已有标签，仅当无法匹配时才新建简短标准名。"

        if is_redacted:
            prompt = (
                EXTRACT_PROMPT
                + f"\n\n图片为用户提供的上传副本，可能仍有隐私信息，patient_name 请返回 null。\n当前选中的成员ID：{member_id}{tabs_hint}"
            )
        else:
            prompt = EXTRACT_PROMPT + tabs_hint

        data = await extract_pages(provider, prompt, data_urls, record.id)
        ext = ExtractionResult(**data)
    except Exception as e:  # noqa: BLE001
        logger.error("Retry extraction failed for report %s: %s", record.id, type(e).__name__)
        record.status = "rejected"
        await db.flush()
        await db.commit()
        await db.refresh(record)
        return _report_to_response(record)

    record.extraction = json.dumps(data, ensure_ascii=False)
    record.report_type = ext.report_type[:128] if ext.report_type else None
    record.report_date = _parse_optional_date(ext.report_date)
    record.summary = ext.summary
    record.patient_name = None if is_redacted else (ext.patient_name[:64] if ext.patient_name else None)
    record.status = "pending"
    await db.flush()
    await db.commit()
    await db.refresh(record)
    return _report_to_response(record)


@router.post("/{member_id}/reports/{report_id}/cancel", response_model=ReportRecordResponse)
async def cancel_report(
    member_id: int,
    report_id: int,
    db: AsyncSession = Depends(get_db),
) -> ReportRecordResponse:
    """Cancel a pending report."""
    await _ensure_member(db, member_id)
    r = await db.execute(
        select(ReportRecord)
        .where(
            ReportRecord.id == report_id,
            ReportRecord.member_id == member_id,
        )
        .with_for_update()
    )
    record = r.scalars().first()
    if not record:
        raise HTTPException(status_code=404, detail="报告不存在")
    _guard_extraction(record)
    if record.status not in ("pending", "extracting", "uploaded"):
        raise HTTPException(status_code=400, detail=f"当前状态 {record.status} 不可取消")
    record.status = "cancelled"
    await db.flush()
    await db.commit()
    await db.refresh(record)
    return _report_to_response(record)


@router.post("/{member_id}/reports/rebuild-embeddings", dependencies=[Depends(rate_limited("reports", 10))])
async def rebuild_embeddings(
    member_id: int,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Rebuild embeddings for all archived reports of a member."""
    await _ensure_member(db, member_id)
    r = await db.execute(
        select(ReportRecord).where(
            ReportRecord.member_id == member_id,
            ReportRecord.status == "archived",
        )
    )
    records = r.scalars().all()

    from app.services.rag import generate_and_store_embedding
    success = 0
    skipped = 0
    failed = 0
    for record in records:
        if not record.confirmed_extraction:
            skipped += 1
            continue
        try:
            extraction_data = json.loads(record.confirmed_extraction)
            async with db.begin_nested():
                chunk = await generate_and_store_embedding(db, member_id, record, extraction_data)
            if chunk:
                success += 1
            else:
                skipped += 1
        except Exception as e:
            logger.warning("Rebuild embedding failed for report %s: %s", record.id, type(e).__name__)
            failed += 1

    await db.commit()
    return {
        "total": len(records),
        "success": success,
        "skipped": skipped,
        "failed": failed,
    }
