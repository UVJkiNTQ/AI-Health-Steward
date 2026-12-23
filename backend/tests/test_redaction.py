"""Tests for separated original vs. redacted report image storage and LLM dispatch."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from PIL import Image
from starlette.datastructures import Headers, UploadFile

from app.api.routes import reports as reports_route
from app.services import file_storage
from app.services.consultation import ConsultationService


def _make_png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (40, 40)) -> bytes:
    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _avg_rgb_from_data_url(data_url: str) -> tuple[float, float, float]:
    _, b64 = data_url.split(",", 1)
    img = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
    pixels = list(img.get_flattened_data())
    n = len(pixels)
    return (
        sum(p[0] for p in pixels) / n,
        sum(p[1] for p in pixels) / n,
        sum(p[2] for p in pixels) / n,
    )


def _make_upload(data: bytes, filename: str, content_type: str) -> UploadFile:
    return UploadFile(
        file=io.BytesIO(data),
        filename=filename,
        headers=Headers({"content-type": content_type}),
    )


class _FakeScalarResult:
    def __init__(self, items):
        self._items = items

    def first(self):
        return self._items[0] if self._items else None

    def all(self):
        return list(self._items)


class _FakeResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return _FakeScalarResult(self._items)

    def all(self):
        return list(self._items)


class _FakeDB:
    def __init__(self, member_id: int = 1, record=None):
        self.member_id = member_id
        self.record = record
        self._next_id = 100
        self.added = []

    def add(self, obj):
        self.added.append(obj)
        if getattr(obj, "id", None) is None:
            self._next_id += 1
            obj.id = self._next_id
        for field in (
            "saved_metrics",
            "saved_diagnoses",
            "saved_medications",
            "saved_lab_tests",
            "saved_exam_findings",
        ):
            if hasattr(obj, field) and getattr(obj, field) is None:
                setattr(obj, field, 0)
        self.record = obj

    async def flush(self):
        pass

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass

    async def delete(self, obj):
        self.record = None

    async def execute(self, stmt):
        sql = str(stmt)
        if "FROM family_members" in sql:
            member = SimpleNamespace(id=self.member_id, name="测试用户", member_relation="self")
            return _FakeResult([member])
        if "FROM report_records" in sql:
            return _FakeResult([self.record] if self.record is not None else [])
        return _FakeResult([])


class _CapturingMultimodalProvider:
    def __init__(self):
        self.sent_image_urls: list[str] = []
        self.sent_system_prompts: list[str] = []

    async def chat(self, messages, temperature=0.1, max_tokens=4096):
        for msg in messages:
            if msg.role == "system" and isinstance(msg.content, str):
                self.sent_system_prompts.append(msg.content)
            if isinstance(msg.content, list):
                for part in msg.content:
                    if part.get("type") == "image_url":
                        self.sent_image_urls.append(part["image_url"]["url"])
        payload = {
            "patient_name": None,
            "report_type": "血常规",
            "report_date": "2025-01-01",
            "summary": "正常",
            "metrics": [],
            "diagnoses": [],
            "medications": [],
            "lab_tests": [],
            "exam_findings": [],
        }
        return SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))


class _FakeRouter:
    def __init__(self, multimodal):
        self._multimodal = multimodal

    def get_multimodal_provider(self):
        return self._multimodal


def test_redacted_pages_lifecycle(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(file_storage.settings, "UPLOAD_DIR", str(tmp_path))
    red_png = _make_png_bytes((220, 20, 20))
    blue_png = _make_png_bytes((20, 20, 220))

    saved = file_storage.save_redacted_pages(42, [(red_png, "image/png"), (blue_png, "image/png")])
    assert [p.name for p in saved] == ["page_001.jpg", "page_002.jpg"]

    urls = file_storage.load_redacted_data_urls(42)
    assert urls is not None and len(urls) == 2
    r1, g1, b1 = _avg_rgb_from_data_url(urls[0])
    r2, g2, b2 = _avg_rgb_from_data_url(urls[1])
    assert r1 > 180 and b1 < 60
    assert b2 > 180 and r2 < 60

    file_storage.delete_redacted_pages(42)
    assert file_storage.load_redacted_data_urls(42) is None


def test_read_redacted_uploads_rejects_pdf():
    bad = _make_upload(b"%PDF-1.4", "bad.pdf", "application/pdf")
    with pytest.raises(HTTPException) as exc:
        reports_route._read_redacted_uploads([bad])
    assert exc.value.status_code == 415


@pytest.mark.asyncio
async def test_upload_and_retry_only_send_redacted_images(tmp_path: Path, monkeypatch):
    upload_dir = tmp_path / "uploads"
    userdata_dir = tmp_path / "userdata"
    upload_dir.mkdir()
    userdata_dir.mkdir()
    monkeypatch.setattr(reports_route, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(reports_route.settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setattr(reports_route.settings, "USERDATA_DIR", str(userdata_dir))

    # Original is bright RED, redacted version is solid BLACK.
    orig_png = _make_png_bytes((240, 0, 0))
    redacted_png = _make_png_bytes((0, 0, 0))

    db = _FakeDB(member_id=1)
    mm = _CapturingMultimodalProvider()
    router = _FakeRouter(mm)

    resp = await reports_route.upload_report(
        member_id=1,
        source="report_page",
        file=_make_upload(orig_png, "lab.png", "image/png"),
        redacted_files=[_make_upload(redacted_png, "redacted_page_1.png", "image/png")],
        model_router=router,
        db=db,
    )

    # Original file saved untouched on disk.
    orig_saved = upload_dir / f"{resp.id}.png"
    assert orig_saved.read_bytes() == orig_png
    assert db.record.is_redacted is True

    # Only redacted (black) image was sent to the LLM, and family member names were NOT leaked.
    assert len(mm.sent_image_urls) == 1
    assert all("测试用户" not in p for p in mm.sent_system_prompts)
    r, g, b = _avg_rgb_from_data_url(mm.sent_image_urls[0])
    assert max(r, g, b) < 20

    # Retry must also send ONLY the saved redacted image, never the red original.
    db.record.status = "rejected"
    mm.sent_image_urls.clear()
    mm.sent_system_prompts.clear()
    await reports_route.retry_extraction(
        member_id=1,
        report_id=resp.id,
        model_router=router,
        db=db,
    )
    assert len(mm.sent_image_urls) == 1
    assert all("测试用户" not in p for p in mm.sent_system_prompts)
    r2, g2, b2 = _avg_rgb_from_data_url(mm.sent_image_urls[0])
    assert max(r2, g2, b2) < 20

    # If redacted files vanish on a redacted report, retry MUST refuse instead of leaking original.
    file_storage.delete_redacted_pages(resp.id)
    db.record.status = "rejected"
    with pytest.raises(HTTPException) as exc:
        await reports_route.retry_extraction(
            member_id=1,
            report_id=resp.id,
            model_router=router,
            db=db,
        )
    assert exc.value.status_code == 409

    # Deleting report cleans up both original and redacted files.
    await reports_route.delete_report(member_id=1, report_id=resp.id, db=db)
    assert not orig_saved.exists()
    assert not file_storage.get_redacted_dir(resp.id).exists()


@pytest.mark.asyncio
async def test_consultation_create_report_only_sends_redacted_pages(tmp_path: Path, monkeypatch):
    upload_dir = tmp_path / "uploads"
    userdata_dir = tmp_path / "userdata"
    upload_dir.mkdir()
    userdata_dir.mkdir()
    monkeypatch.setattr(file_storage.settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setattr(file_storage.settings, "USERDATA_DIR", str(userdata_dir))
    monkeypatch.setattr(reports_route, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(reports_route.settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setattr(reports_route.settings, "USERDATA_DIR", str(userdata_dir))

    orig_png = _make_png_bytes((240, 0, 0))
    redacted_png = _make_png_bytes((0, 10, 20))
    orig_data_url = f"data:image/png;base64,{base64.b64encode(orig_png).decode('utf-8')}"

    db = _FakeDB(member_id=1)
    mm = _CapturingMultimodalProvider()
    service = ConsultationService(router=_FakeRouter(mm), tool_registry=None, db=db)

    result = await service._create_report_record(
        member_id=1,
        image_data_url=orig_data_url,
        redacted_pages=[(redacted_png, "image/png")],
    )

    # Original preserved in UPLOAD_DIR and resolvable by reports._resolve_file_path.
    orig_saved = upload_dir / f"{result['id']}.png"
    assert orig_saved.read_bytes() == orig_png
    assert reports_route._resolve_file_path(db.record) == orig_saved.resolve()

    # LLM only received the dark redacted image and no real member names.
    assert len(mm.sent_image_urls) == 1
    assert all("测试用户" not in p for p in mm.sent_system_prompts)
    r, g, b = _avg_rgb_from_data_url(mm.sent_image_urls[0])
    assert r < 25 and g < 35 and b < 45


def test_review_regressions(tmp_path: Path):
    from app.api.routes import pairing as pairing_route
    from app.api.routes import settings as settings_route
    from app.services.checkup_rules import generate_candidates
    from app.services.extraction_rules import normalize_extraction
    from app.services.image_utils import merge_extractions

    # 1. pairing._invalidate_pairing_cache is actually imported (not trapped in docstring)
    assert callable(pairing_route._invalidate_pairing_cache)

    # 2. paired_devices excluded from health export/wipe tables
    assert "paired_devices" in settings_route._CONFIG_ONLY_TABLES

    # 3. _update_env_file rejects newline injection & non-http base URLs
    env_file = tmp_path / ".env"
    env_file.write_text("TEXT_API_KEY=\n", encoding="utf-8")
    with pytest.raises(HTTPException) as exc:
        settings_route._update_env_file(str(env_file), {"TEXT_API_KEY": "ok\nAUTH_TOKEN="})
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc2:
        settings_route._update_env_file(str(env_file), {"TEXT_API_BASE": "file:///etc/passwd"})
    assert exc2.value.status_code == 400

    # 4. checkup_rules handles timezone-aware recent_exams and does not misflag non-smokers
    res = generate_candidates({
        "基本信息": {"age": 35, "sex": "男"},
        "生活方式": {"smoking": {"status": "从不吸烟"}},
        "既往史与现病史": {"medical_history": []},
        "家族史": {"family_history": []},
        "近期检查记录": {"recent_exams": [{"name": "血常规", "measured_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(), "is_abnormal": False}]},
        "特殊状态": {},
    })
    assert "lung_func" not in res["candidates"]
    assert "血常规" in res["recent_exams_deduped"]

    # 5. extraction_rules normalizes metric aliases
    norm = normalize_extraction({"metrics": [{"metric_name": "postprandial_glucose_2h", "value": 7.1}]})
    assert norm["metrics"][0]["metric_name"] == "postmeal_glucose"

    # 6. merge_extractions preserves same test_name from different lab panels
    merged = merge_extractions([
        {"lab_tests": [{"report_name": "血常规", "test_name": "白细胞", "value": 6.2}]},
        {"lab_tests": [{"report_name": "尿常规", "test_name": "白细胞", "value": 0.0}]},
    ])
    assert len(merged["lab_tests"]) == 2

