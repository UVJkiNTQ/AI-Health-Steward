"""Settings endpoints: provider config read/write, health check, data export, data wipe."""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import Base, get_db
from app.models.assessments import ScaleResult  # noqa: F401  (registers metadata)
from app.models.family import FamilyMember  # noqa: F401
from app.models.health import (  # noqa: F401
    Allergy,
    ChatMessage,
    CheckupReport,
    Diagnosis,
    FamilyHistory,
    Lifestyle,
    Medication,
    MetricRecord,
    ReportRecord,
)
from app.models.summaries import HealthSummary  # noqa: F401
from app.models.tasks import HealthTask  # noqa: F401
from app.providers.router import ModelRouter, get_model_router

router = APIRouter(prefix="/settings", tags=["settings"])

logger = logging.getLogger(__name__)

# Tables that hold family health data. Derived from the ORM metadata instead of
# a hand-maintained list: the previous hardcoded list silently omitted
# surgeries, vaccinations, report_chunks and data_provenances, so "导出全部数据"
# lost records and "清除所有健康数据" left them in the database.
# Config-only tables are excluded on purpose — channel credentials are not
# health data and should survive an export/wipe cycle.
_CONFIG_ONLY_TABLES = {"alembic_version", "feishu_channels", "paired_devices"}


def _health_tables() -> list[Any]:
    """Health-data tables in dependency order (parents before children)."""
    return [t for t in Base.metadata.sorted_tables if t.name not in _CONFIG_ONLY_TABLES]



def _mask(s: str) -> str:
    """Mask a secret with fixed 6 asterisks."""
    if not s:
        return ""
    return "******"


# ---- Provider config read ----

@router.get("/providers")
async def get_provider_config() -> dict[str, Any]:
    """Return masked provider configuration for display."""
    _s = get_settings()
    return {
        "multimodal_api": {
            "base_url": _s.MULTIMODAL_API_BASE,
            "api_key": _mask(_s.MULTIMODAL_API_KEY),
            "model": _s.MULTIMODAL_API_MODEL,
            "is_configured": bool(_s.MULTIMODAL_API_KEY),
        },
        "text_api": {
            "base_url": _s.TEXT_API_BASE,
            "api_key": _mask(_s.TEXT_API_KEY),
            "model": _s.TEXT_API_MODEL,
            "is_configured": bool(_s.TEXT_API_KEY),
        },
        "local_llm": {
            "base_url": _s.LOCAL_LLM_BASE,
            "model": _s.LOCAL_LLM_MODEL,
            "is_configured": True,
        },
        "text_provider_priority": _s.TEXT_PROVIDER_PRIORITY,
        "embedding": {
            "base_url": _s.EMBEDDING_API_BASE or _s.TEXT_API_BASE,
            "api_key": _mask(_s.EMBEDDING_API_KEY or ("" if _s.EMBEDDING_API_BASE else _s.TEXT_API_KEY)),
            "model": _s.EMBEDDING_MODEL,
            "is_configured": bool(_s.EMBEDDING_MODEL),
        },
    }


# ---- Provider config write ----

class ProviderUpdatePayload(BaseModel):
    """Payload for updating model provider config. Only non-None fields are updated."""
    multimodal_api_base: Optional[str] = None
    multimodal_api_key: Optional[str] = None
    multimodal_api_model: Optional[str] = None
    text_api_base: Optional[str] = None
    text_api_key: Optional[str] = None
    text_api_model: Optional[str] = None
    local_llm_base: Optional[str] = None
    local_llm_model: Optional[str] = None
    text_provider_priority: Optional[str] = None
    embedding_api_base: Optional[str] = None
    embedding_api_key: Optional[str] = None
    embedding_model: Optional[str] = None


# Maps payload field names to .env variable names
_FIELD_TO_ENV: dict[str, str] = {
    "multimodal_api_base": "MULTIMODAL_API_BASE",
    "multimodal_api_key": "MULTIMODAL_API_KEY",
    "multimodal_api_model": "MULTIMODAL_API_MODEL",
    "text_api_base": "TEXT_API_BASE",
    "text_api_key": "TEXT_API_KEY",
    "text_api_model": "TEXT_API_MODEL",
    "local_llm_base": "LOCAL_LLM_BASE",
    "local_llm_model": "LOCAL_LLM_MODEL",
    "text_provider_priority": "TEXT_PROVIDER_PRIORITY",
    "embedding_api_base": "EMBEDDING_API_BASE",
    "embedding_api_key": "EMBEDDING_API_KEY",
    "embedding_model": "EMBEDDING_MODEL",
}


def _validate_env_value(key: str, val: str) -> str:
    """Reject control characters that would inject extra lines into .env."""
    if any(ch in val for ch in ("\r", "\n", "\x00")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"配置项 {key} 包含非法换行或控制字符",
        )
    if "$" + "{" in val:
        raise HTTPException(422, "配置值不能包含环境变量插值")
    if key.endswith("_BASE") and val.strip():
        from urllib.parse import urlparse

        parsed = urlparse(val.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"配置项 {key} 必须为有效的 http/https 地址",
            )
    return val


def _update_env_file(env_path: str, updates: dict[str, str]) -> None:
    """Write updated key-value pairs into .env file, preserving other lines."""
    for key, val in updates.items():
        _validate_env_value(key, val)
    if not os.path.isfile(env_path):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="配置文件 .env 不存在",
        )

    with open(env_path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    def encode(value):
        return "'" + value.replace(chr(92), chr(92) * 2).replace("'", chr(92) + "'") + "'"

    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    updated_keys: set[str] = set()
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        # Skip comments and empty lines
        if not stripped or stripped.startswith("#"):
            new_lines.append(line)
            continue

        # Parse KEY=VALUE
        match = re.match(r"^([A-Z_]+)=(.*)$", stripped)
        if match:
            key = match.group(1)
            if key in updates:
                val = updates[key]
                new_lines.append(f"{key}={encode(val)}\n")
                updated_keys.add(key)
                continue

        new_lines.append(line)

    # Append any keys that weren't already in the file
    for key, val in updates.items():
        if key not in updated_keys:
            new_lines.append(f"{key}={encode(val)}\n")

    from io import StringIO
    from dotenv import dotenv_values
    parsed = dotenv_values(stream=StringIO("".join(new_lines)))
    if any(parsed.get(key) != val for key, val in updates.items()):
        raise HTTPException(422, "配置值无法无损写入，请检查引号或变量引用")
    import tempfile
    import errno
    path = os.path.abspath(env_path)
    folder = os.path.dirname(path)
    # Rootless Docker mounts the config file, while /app can be read-only.
    tmp_dir = folder if os.access(folder, os.W_OK) else None
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=tmp_dir, delete=False) as tmp:
        tmp.writelines(new_lines)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.replace(tmp.name, path)
    except OSError as exc:
        if exc.errno not in (errno.EBUSY, errno.EXDEV, errno.EACCES) or not os.access(path, os.W_OK):
            raise
        # Docker bind-mounted files cannot be renamed over.
        with open(path, "r+", encoding="utf-8") as target:
            original = target.read()
            try:
                target.seek(0)
                target.writelines(new_lines)
                target.truncate()
                target.flush()
                os.fsync(target.fileno())
            except OSError:
                target.seek(0)
                target.write(original)
                target.truncate()
                raise
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


@router.put("/providers")
async def update_provider_config(payload: ProviderUpdatePayload) -> dict[str, Any]:
    """Update model provider config in .env file and reload settings."""
    updates: dict[str, str] = {}
    for field, env_key in _FIELD_TO_ENV.items():
        val = getattr(payload, field)
        if val is not None:
            updates[env_key] = val

    config = get_settings()
    for prefix in ("TEXT", "MULTIMODAL", "EMBEDDING"):
        base, key = prefix + "_API_BASE", prefix + "_API_KEY"
        if base in updates and updates[base] != getattr(config, base) and key not in updates:
            updates[key] = ""
    if updates.get("TEXT_PROVIDER_PRIORITY", "text_api") not in {"text_api", "local_llm"}:
        raise HTTPException(422, "无效的文字模型优先级")
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No fields to update.",
        )

    env_path = get_settings().env_file_path
    _update_env_file(env_path, updates)

    # Also update process environment variables, because Pydantic Settings
    # prioritizes os.environ over .env file values
    for key, val in updates.items():
        os.environ[key] = val

    # Clear cached singletons so next request rebuilds with new values
    from app.core.config import get_settings as _gs
    from app.providers.router import get_model_router as _gmr
    _gs.cache_clear()
    _gmr.cache_clear()

    return {
        "updated": True,
        "fields": list(updates.keys()),
        "message": "配置已写入 .env 并即时生效",
    }


# ---- Health check ----

@router.get("/providers/health")
async def providers_health(
    router_dep: ModelRouter = Depends(get_model_router),
) -> dict[str, Any]:
    """Health-check each configured provider."""
    results: dict[str, Any] = {}
    if router_dep.multimodal_provider.is_configured:
        results["multimodal_api"] = await router_dep.multimodal_provider.health_check()
    if router_dep.text_api_provider.is_configured:
        results["text_api"] = await router_dep.text_api_provider.health_check()
    if router_dep.local_llm_provider.is_configured:
        results["local_llm"] = await router_dep.local_llm_provider.health_check()
    from app.providers.embedding import EmbeddingProvider
    emb = EmbeddingProvider()
    if emb.is_configured:
        results["embedding"] = await emb.health_check()
    return results


# ---- Data export ----

@router.get("/export")
async def export_all_data(db: AsyncSession = Depends(get_db)) -> StreamingResponse:
    """Export all family health data as a single JSON file."""
    tables = _health_tables()
    payload: dict[str, Any] = {
        "_meta": {
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "app_version": "0.1.0",
            "tables": [t.name for t in tables],
        }
    }
    for table in tables:
        rows = (await db.execute(select(table))).mappings().all()
        payload[table.name] = [dict(row) for row in rows]

    content = json.dumps(payload, ensure_ascii=False, default=str, indent=2)
    filename = f"health-data-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    return StreamingResponse(
        iter([content]),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---- Data wipe ----

def _purge_user_files(reports=(), summaries=()) -> int:
    """Remove only known artifacts, never the contents of a configured root."""
    from pathlib import Path
    from app.api.routes.reports import EXT_MAP
    config = get_settings()
    root = Path(config.USERDATA_DIR).resolve()
    uploads = Path(config.UPLOAD_DIR).resolve()
    targets = set()
    for report in reports:
        if "/" in report.file_name:
            targets.add((root, root / report.file_name))
        targets.add((uploads, uploads / f"{report.id}{EXT_MAP.get(report.file_type, '.bin')}"))
        for page in (uploads / "redacted" / str(report.id)).glob("page_*.jpg"):
            targets.add((uploads, page))
    for summary in summaries:
        day = summary.period_start
        parent = root / f"member_{summary.member_id}" / str(day.year)
        if summary.period == "annual":
            targets.add((root, parent / f"年度总结_{day.year}.md"))
        elif summary.period == "monthly":
            targets.add((root, parent / f"{day.month:02d}" / f"月度总结_{day:%Y-%m}.md"))
    removed = 0
    for base, path in targets:
        if not path.exists():
            continue
        if (base in {Path(base.anchor), Path.home().resolve()} or path.is_symlink()
                or path.resolve() != path.absolute() or base not in path.resolve().parents):
            raise HTTPException(409, "文件路径不安全，已停止清理")
        try:
            path.unlink()
        except OSError as exc:
            raise HTTPException(500, "部分文件未能清理，请检查文件权限和备份") from exc
        removed += 1
    return removed


@router.delete("/data", status_code=status.HTTP_200_OK)
async def wipe_all_data(
    # No default: the guard must not be satisfiable by omitting the parameter.
    # With `confirm: str = "DELETE"` a bare DELETE /settings/data wiped the
    # entire database, making the "requires explicit confirmation" contract
    # meaningless.
    confirm: str = "",
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Delete ALL health data (rows + stored files). Requires confirm=DELETE."""
    if confirm != "DELETE":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="需要显式确认：请携带 ?confirm=DELETE",
        )
    reports = (await db.execute(select(ReportRecord))).scalars().all()
    summaries = (await db.execute(select(HealthSummary))).scalars().all()
    deleted: dict[str, int] = {}
    # Reverse dependency order so foreign keys stay satisfied.
    for table in reversed(_health_tables()):
        result = await db.execute(delete(table))
        deleted[table.name] = result.rowcount or 0
    await db.commit()
    files_removed = _purge_user_files(reports, summaries)
    return {
        "deleted": True,
        "tables": deleted,
        "files_removed": files_removed,
        "message": "数据库和已登记文件已清除，请检查历史目录及备份",
    }


# ---- User data directory ----

@router.get("/userdata")
async def get_userdata_config() -> dict[str, Any]:
    """Return current userdata directory path."""
    return {
        "userdata_dir": get_settings().USERDATA_DIR,
        "exists": os.path.isdir(get_settings().USERDATA_DIR),
    }


class UserDataPathUpdate(BaseModel):
    new_path: str


@router.put("/userdata")
async def update_userdata_path(payload: UserDataPathUpdate) -> dict[str, Any]:
    """Copy into an unused directory, retaining the original."""
    import shutil
    from pathlib import Path

    config = get_settings()
    old = Path(config.USERDATA_DIR).resolve()
    new = Path(payload.new_path).expanduser().resolve()
    if new == old:
        return {"updated": False, "message": "新路径与当前路径相同"}
    if Path("/.dockerenv").exists() or os.environ.get("USERDATA_DIR"):
        raise HTTPException(409, "目录由部署环境管理，请停服备份后修改挂载路径")
    if new.exists() or old in new.parents or new in old.parents or not old.is_dir():
        raise HTTPException(409, "请指定不存在且与当前目录互不包含的新目录")
    if any(path.is_symlink() for path in old.rglob("*")):
        raise HTTPException(409, "目录包含符号链接，请手动备份迁移")
    try:
        shutil.copytree(old, new)
        _update_env_file(config.env_file_path, {"USERDATA_DIR": str(new)})
    except OSError as exc:
        raise HTTPException(500, "复制或切换目录失败，原件保留，请检查目标目录") from exc
    get_settings.cache_clear()
    return {"updated": True, "old_path": str(old), "new_path": str(new),
            "message": "已复制，原件保留。请重启并核对报告后再处理旧目录。"}
