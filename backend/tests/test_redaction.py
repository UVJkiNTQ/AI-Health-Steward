"""Tests for separated original vs. redacted report image storage and LLM dispatch."""
from __future__ import annotations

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
    pixels = list(img.getdata())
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

    async def chat(self, messages, temperature=0.1, max_tokens=4096):
        for msg in messages:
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

    # Only redacted (black) image was sent to the LLM.
    assert len(mm.sent_image_urls) == 1
    r, g, b = _avg_rgb_from_data_url(mm.sent_image_urls[0])
    assert max(r, g, b) < 20

    # Retry must also send ONLY the saved redacted image, never the red original.
    db.record.status = "rejected"
    mm.sent_image_urls.clear()
    await reports_route.retry_extraction(
        member_id=1,
        report_id=resp.id,
        model_router=router,
        db=db,
    )
    assert len(mm.sent_image_urls) == 1
    r2, g2, b2 = _avg_rgb_from_data_url(mm.sent_image_urls[0])
    assert max(r2, g2, b2) < 20

    # Deleting report cleans up redacted files.
    assert file_storage.get_redacted_dir(resp.id).exists()
    await reports_route.delete_report(member_id=1, report_id=resp.id, db=db)
    assert not file_storage.get_redacted_dir(resp.id).exists()


@pytest.mark.asyncio
async def test_consultation_create_report_only_sends_redacted_pages(tmp_path: Path, monkeypatch):
    upload_dir = tmp_path / "uploads"
    userdata_dir = tmp_path / "userdata"
    upload_dir.mkdir()
    userdata_dir.mkdir()
    monkeypatch.setattr(file_storage.settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setattr(file_storage.settings, "USERDATA_DIR", str(userdata_dir))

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

    # Original preserved in USERDATA_DIR.
    orig_saved = userdata_dir / f"{result['id']}.png"
    assert orig_saved.read_bytes() == orig_png

    # LLM only received the dark redacted image.
    assert len(mm.sent_image_urls) == 1
    r, g, b = _avg_rgb_from_data_url(mm.sent_image_urls[0])
    assert r < 25 and g < 35 and b < 45
