"""Exercise ORM transactions without opening the application database."""
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import BigInteger, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm.exc import StaleDataError

from app.api.routes.metrics import create_group, MetricBatch
from app.core.database import Base
from app.models.family import FamilyMember
from app.models.health import FamilyHistory, ChatMessage, MetricRecord, ReportRecord, DraftReceipt
from app.models.tasks import HealthTask


@compiles(BigInteger, "sqlite")
def integer_pk(element, compiler, **kw):
    return "INTEGER"


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [m.__table__ for m in (FamilyMember, MetricRecord, ReportRecord, ChatMessage, HealthTask, DraftReceipt, FamilyHistory)]
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=tables)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as db:
            db.add(FamilyMember(id=1, name="sample", gender="male"))
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_atomic_metric_and_notification(sessions):
    now = datetime.now(timezone.utc)
    first = dict(metric_name="systolic_blood_pressure", value=180, measured_at=now)
    second = dict(metric_name="diastolic_blood_pressure", value=85, measured_at=now)
    with pytest.raises(HTTPException):
        async with sessions.begin() as db:
            await create_group(1, MetricBatch(entries=[first, dict(second, unit="kg")]), db)
    async with sessions() as db:
        for model in (MetricRecord, ChatMessage, HealthTask):
            assert await db.scalar(select(model.id)) is None
        await create_group(1, MetricBatch(entries=[first, second]), db)
    async with sessions() as db:
        assert len((await db.scalars(select(MetricRecord))).all()) == 2
        assert (await db.scalars(select(ChatMessage))).one().source == "proactive"
        assert (await db.scalars(select(HealthTask))).one().priority == "critical"


@pytest.mark.asyncio
async def test_late_extraction_cannot_overwrite_retry(sessions):
    async with sessions.begin() as db:
        db.add(ReportRecord(id=1, member_id=1, file_name="sample", file_size=1,
                            file_type="image/png", status="extracting"))
    async with sessions() as old, sessions() as retry:
        first = await old.get(ReportRecord, 1)
        current = await retry.get(ReportRecord, 1)
        current.updated_at = datetime.now(timezone.utc)
        await retry.commit()
        first.status = "pending"
        with pytest.raises(StaleDataError):
            await old.commit()


def test_unit_normalization():
    from app.core.reference_ranges import normalize_unit
    assert normalize_unit("heart_rate", "次/分") == "bpm"
    assert normalize_unit("lab:test:unknown", "mg/dL") == "mg/dL"
    with pytest.raises(ValueError):
        normalize_unit("postmeal_glucose", "mg/dL")


@pytest.mark.asyncio
async def test_chat_confirmation_retry_and_latest(sessions):
    from app.api.routes.chat import ConfirmDraft, confirm_chat_draft
    from app.api.routes.metrics import list_metrics

    draft = "a" * 32
    items = [ConfirmDraft(data_type="metric", metric_name="heart_rate", value=80)]
    async with sessions() as db:
        await confirm_chat_draft(1, draft, items, db)
        await confirm_chat_draft(1, draft, items, db)
        assert len(await list_metrics(1, db)) == 1
        items[0].value = 90
        with pytest.raises(HTTPException) as conflict:
            await confirm_chat_draft(1, draft, items, db)
        assert conflict.value.status_code == 409
        await confirm_chat_draft(1, "b" * 32, items, db)
        assert len(await list_metrics(1, db)) == 2
        assert [row.value for row in await list_metrics(1, db, latest=True)] == [90]


@pytest.mark.asyncio
async def test_http_auth_and_family_history(sessions, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from app.core.config import get_settings
    from app.core.database import get_db
    from app.main import app

    async def isolated_db():
        async with sessions.begin() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, isolated_db)
    monkeypatch.setattr(get_settings(), "AUTH_TOKEN", "test-only")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path = "/api/v1/members/1/profile/family-history"
        data = {"relation": "父亲", "disease_name": "sample"}
        assert (await client.post(path, json=data)).status_code == 401
        client.headers["Authorization"] = "Bearer test-only"
        assert (await client.post(path, json=dict(data, relation=" "))).status_code == 422
        response = await client.post(path, json=data)
        assert response.status_code == 201, response.text
        row_id = response.json()["id"]
        async with sessions() as db:
            assert (await db.get(FamilyHistory, row_id)).member_id == 1
        result = await client.delete(f"/api/v1/members/1/profile/records/family_history/{row_id}")
        assert result.status_code == 204
        async with sessions() as db:
            assert await db.get(FamilyHistory, row_id) is None


@pytest.mark.asyncio
async def test_corrected_birth_date_updates_manual_ranges(sessions):
    from app.api.routes.members import update_member
    from app.schemas.family import FamilyMemberUpdate
    from app.core.utils import beijing_today

    async with sessions() as db:
        await create_group(1, MetricBatch(entries=[dict(
            metric_name="postmeal_glucose", value=3.6, measured_at=datetime.now(timezone.utc)
        )]), db)
        assert await db.scalar(select(MetricRecord.is_abnormal))
        await update_member(1, FamilyMemberUpdate(birth_date=beijing_today()), db)
        assert not await db.scalar(select(MetricRecord.is_abnormal))
