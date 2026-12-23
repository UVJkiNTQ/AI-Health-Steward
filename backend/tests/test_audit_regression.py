from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
import pytest
from fastapi.testclient import TestClient
from fastapi import HTTPException

from app.main import app
from app.core.config import get_settings
from app.core.reference_ranges import evaluate_metric
from app.core.assessment_scales import get_scale
from app.api.routes.reports import _build_report_metric, _parse_optional_date, ExtractionResult
from app.api.routes.metrics import create_group, MetricBatch
from app.providers.router import ModelRouter, ProviderNotConfiguredError
from app.providers.embedding import EmbeddingProvider
from app.services.tools.extract_and_save import ExtractAndSaveTool
from app.services.checkup_rules import generate_candidates
from app.services.image_utils import merge_extractions
from app.services.consultation import ConsultationService
from app.services.summary_service import _recheck_due


def test_private_proxy_cannot_authorize(monkeypatch):
    config = get_settings()
    monkeypatch.setattr(config, "AUTH_TOKEN", "")
    client = TestClient(app)
    assert client.get("/api/v1/members").status_code == 401
    assert client.post("/api/v1/pair/code", json={}).status_code == 403
    monkeypatch.setattr(config, "AUTH_TOKEN", "test-only")
    client.headers["Authorization"] = "Bearer test-only"
    assert client.post("/api/v1/pair/code", json={}, headers={"origin": "https://example.invalid"}).status_code == 403
    assert client.post("/api/v1/pair/code", content="{}").status_code == 415
    response = client.post("/api/v1/pair/code", json={})
    assert response.status_code == 200


def test_offline_blocks_cloud(monkeypatch):
    config = get_settings()
    for key, value in dict(OFFLINE_MODE=True, TEXT_API_KEY="test", MULTIMODAL_API_KEY="test",
                           EMBEDDING_MODEL="test", LOCAL_LLM_BASE="http://localhost:1234/v1").items():
        monkeypatch.setattr(config, key, value)
    router = ModelRouter()
    assert router.get_text_provider() is router.local_llm_provider
    assert not router.has_multimodal() and not EmbeddingProvider().is_configured
    monkeypatch.setattr(config, "LOCAL_LLM_BASE", "https://example.invalid")
    with pytest.raises(ProviderNotConfiguredError):
        ModelRouter().get_text_provider()


@pytest.mark.parametrize("raw,num,text", [("阴性", None, "阴性"), ("6.2", 6.2, None),
                                           (None, None, None), (0, 0, None)])
def test_report_values(raw, num, text):
    row = _build_report_metric(1, "lab:sample:result", raw, None, None, None, True, None,
                               datetime.now(timezone.utc), None)
    assert row.value == num and row.text_value == text and row.is_abnormal


def test_multibatch_retains_conflicting_results():
    rows = [{"report_name": "sample", "test_name": "test", "value": n} for n in [None, 1, 2]]
    data = merge_extractions([{"lab_tests": [item]} for item in rows])
    assert data["lab_tests"] == rows
    rows[0].update(reference_lower="阴性", is_abnormal=None)
    assert ExtractionResult(lab_tests=rows).lab_tests[0].reference_lower is None


def test_beijing_dates():
    stamp = ExtractAndSaveTool._parse_datetime("2024-07-01T10:45")
    assert stamp.utcoffset() == timedelta(hours=8)
    assert _parse_optional_date("2024年7月1日") == _parse_optional_date("2024/07/01")
    assert _parse_optional_date("2024/02/30") is None


@pytest.mark.parametrize("name,value", [("postmeal_glucose", 2), ("postmeal_glucose", 2.8),
                                         ("fasting_glucose", 16.7), ("systolic_blood_pressure", 180)])
def test_thresholds_ignore_bad_bounds(name, value):
    assert evaluate_metric(name, value, 30, 0, 999)[2:] == (True, True)


@pytest.mark.parametrize("code,key,value", [("phq9", "phq9", 1), ("stroke", "history", 3),
    ("stroke", "afib", 3), ("hypertension", "bp", 2), ("ascvd", "systolic", 3), ("diabetes", "thirst", 2)])
def test_item_alerts(code, key, value):
    assert get_scale(code).evaluate_red_flags({key: value})


def test_no_adult_candidates_for_child():
    assert not generate_candidates({"基本信息": {"age": 6}})["candidates"]
    assert not generate_candidates({})["candidates"]
    assert _recheck_due("12个月后复查")[0] == 360


@pytest.mark.asyncio
async def test_urgent_chat_does_not_require_model():
    svc = ConsultationService(None, None, AsyncMock())
    svc._save_message = AsyncMock()
    reply, _, risk = await svc.chat(1, "我不想活了")
    assert risk == "A" and "急救" in reply


@pytest.mark.asyncio
async def test_group_does_not_commit_on_invalid_second_entry(monkeypatch):
    db = AsyncMock()
    from app.api.routes import metrics
    monkeypatch.setattr(metrics, "_ensure_member", AsyncMock())
    monkeypatch.setattr(metrics, "create_metric", AsyncMock(side_effect=[object(), HTTPException(422)]))
    row = dict(metric_name="weight", value=65, measured_at="2020-01-01T00:00:00Z")
    with pytest.raises(HTTPException):
        await create_group(1, MetricBatch(entries=[row, row]), db)
    db.commit.assert_not_awaited()


def test_multipart_auth_precedes_parsing():
    response = TestClient(app).post("/api/v1/members/1/reports/upload",
                                    headers={"content-type": "multipart/form-data"}, content=b"invalid")
    assert response.status_code == 401


def test_relative_lab_bounds():
    row = _build_report_metric(1, "lab:sample:result", "20", None, 1, 8, False, None,
                               datetime.now(timezone.utc), None)
    assert row.is_abnormal and row.is_critical


def test_unrecognized_metric_survives():
    from app.services.extraction_rules import normalize_extraction
    result = normalize_extraction({"metrics": [{"metric_name": "sample", "value": 4.2}]})
    assert result["lab_tests"][0]["value"] == 4.2
