"""Compress images and split PDFs into per-page images for multimodal API."""
from __future__ import annotations

import base64
import io
import json
import logging
import re

logger = logging.getLogger(__name__)


def parse_model_json(raw: str) -> dict:
    """Parse JSON from model output, handling common formatting issues.

    Handles:
    - Markdown code blocks (```json ... ```)
    - Leading/trailing prose ("以下是结果：\n{...}")
    - Trailing commas before closing brackets
    """
    raw = raw.strip()

    # Strip markdown code fences
    if raw.startswith("```"):
        lines = raw.split("\n")
        lines = [l for l in lines if not l.strip().startswith("```")]
        raw = "\n".join(lines).strip()

    # If there's prose before the JSON, find the first { and last }
    first_brace = raw.find("{")
    last_brace = raw.rfind("}")
    if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
        raw = raw[first_brace : last_brace + 1]

    # Remove trailing commas (common model mistake)
    raw = re.sub(r",\s*([}\]])", r"\1", raw)

    result = json.loads(raw)
    return result if isinstance(result, dict) else {}

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_LONG_EDGE = 2048
JPEG_QUALITY = 80


def _compress_image_bytes(raw: bytes, mime: str) -> bytes:
    try:
        from PIL import Image, ImageOps
    except ImportError:
        logger.warning("Pillow not installed, skipping compression")
        return raw

    img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "WEBP")))
    if img.mode != "RGB":
        img = img.convert("RGB")

    w, h = img.size
    long_edge = max(w, h)
    if long_edge > MAX_LONG_EDGE:
        scale = MAX_LONG_EDGE / long_edge
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    result = buf.getvalue()

    q = JPEG_QUALITY
    while len(result) > MAX_IMAGE_BYTES and q > 30:
        q -= 15
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q, optimize=True)
        result = buf.getvalue()

    return result


def _pdf_to_images(raw: bytes) -> list[bytes]:
    try:
        import fitz
    except ImportError:
        raise RuntimeError("PyMuPDF not installed, cannot process PDF")

    images: list[bytes] = []
    with fitz.open(stream=raw, filetype="pdf") as doc:
        if not 1 <= len(doc) <= 50:
            raise ValueError("PDF 页数须为 1 至 50 页")
        for page in doc:
            if page.rect.width * page.rect.height * 4 > 16000000 or max(page.rect.width, page.rect.height) > 8192:
                raise ValueError("PDF 页面尺寸过大")
            mat = fitz.Matrix(2, 2)
            pix = page.get_pixmap(matrix=mat)
            png_bytes = pix.tobytes("png")
            compressed = _compress_image_bytes(png_bytes, "image/png")
            images.append(compressed)
    return images


def prepare_for_multimodal(raw: bytes, mime: str) -> list[str]:
    """Convert raw file to list of data URLs for multimodal API.

    Images: compress -> single data URL.
    PDFs: each page -> compressed JPEG -> one data URL per page.
    """
    if mime == "application/pdf":
        image_list = _pdf_to_images(raw)
    else:
        image_list = [_compress_image_bytes(raw, mime)]

    data_urls: list[str] = []
    for img_bytes in image_list:
        b64 = base64.b64encode(img_bytes).decode("utf-8")
        data_urls.append(f"data:image/jpeg;base64,{b64}")
    return data_urls


async def prepare_for_multimodal_async(raw: bytes, mime: str) -> list[str]:
    """Async wrapper — runs the CPU-bound PDF conversion in a thread.

    The sync version (prepare_for_multimodal) calls fitz/Pillow which are
    blocking C libraries. Calling it directly inside an async event loop
    (e.g. SSE chat_stream) blocks all other coroutines until conversion
    finishes, which can cause multimodal API calls to appear to "hang".
    """
    import asyncio

    return await asyncio.to_thread(prepare_for_multimodal, raw, mime)


def _images_to_data_urls(pages: list[tuple[bytes, str]]) -> list[str]:
    """Compress already-rendered image pages and encode them as JPEG data URLs."""
    data_urls: list[str] = []
    for raw, mime in pages:
        compressed = _compress_image_bytes(raw, mime)
        b64 = base64.b64encode(compressed).decode("utf-8")
        data_urls.append(f"data:image/jpeg;base64,{b64}")
    return data_urls


async def images_to_data_urls_async(pages: list[tuple[bytes, str]]) -> list[str]:
    """Async wrapper for compressing pre-rendered (redacted) image pages."""
    import asyncio

    return await asyncio.to_thread(_images_to_data_urls, pages)


# 多模态 API 单轮图片数上限(实测确定 = 4)。
# 多页 PDF 会每页转一张图, 一次发送过多会触发 code 10043 "image count in one round exceeds limit"。
# 实测: 4 张成功, 5 张失败 -> 上限为 4。
MAX_IMAGES_PER_ROUND = 1

# 提取 JSON 中需要合并去重的数组字段(按内容去重, 忽略顺序)
_LIST_FIELDS = ["metrics", "diagnoses", "medications", "lab_tests", "exam_findings"]
# 提取 JSON 中取第一个非 null 的标量字段
_SCALAR_FIELDS = ["patient_name", "report_type", "report_date"]


def chunk_data_urls(urls: list[str], batch_size: int = MAX_IMAGES_PER_ROUND) -> list[list[str]]:
    """Split data URLs into batches each with at most ``batch_size`` images.

    Multi-page PDFs produce one data URL per page. Sending them all in a single
    multimodal round can exceed the provider's per-round image limit (e.g. iFlytek
    code 10043), so we chunk them for sequential per-batch extraction.
    """
    return [urls[i : i + batch_size] for i in range(0, len(urls), batch_size)]


def _dedupe(items: list, key_field: str | tuple[str, ...] | None = None) -> list:
    """Deduplicate list of dicts by a key field or composite tuple of fields."""
    if not key_field:
        # Fall back to full-content dedupe
        seen = set()
        out = []
        for it in items:
            if isinstance(it, dict):
                key = tuple(sorted((k, str(v)) for k, v in it.items()))
            else:
                key = (str(it),)
            if key in seen:
                continue
            seen.add(key)
            out.append(it)
        return out

    # Dedupe by key_field(s), keep first occurrence (reduce step will handle merging)
    fields = (key_field,) if isinstance(key_field, str) else key_field
    seen_keys = set()
    out = []
    for it in items:
        if not isinstance(it, dict) or not any(f in it for f in fields):
            out.append(it)
            continue
        k = tuple(str(it.get(f, "")) for f in fields)
        if k in seen_keys:
            continue
        seen_keys.add(k)
        out.append(it)
    return out


def merge_extractions(batches: list[dict]) -> dict:
    """Merge several per-batch extraction JSONs into a single report JSON.

    Each batch is a full EXTRACT_PROMPT-shaped dict from a subset of the PDF pages.
    We merge list fields (dedupe by content), take the first non-null value for scalar
    fields (patient_name / report_type / report_date), and join summaries.
    """
    if not batches:
        return {}
    if len(batches) == 1:
        return batches[0]

    merged: dict = {}
    for field in _LIST_FIELDS:
        items = []
        for b in batches:
            v = b.get(field) or []
            if isinstance(v, list):
                items.extend(v)
        if items:
            merged[field] = _dedupe(items)
        else:
            merged[field] = []
    # scalar fields: first non-null
    for field in _SCALAR_FIELDS:
        merged[field] = next((b.get(field) for b in batches if b.get(field)), None)
    # summary: join non-empty summaries
    summaries = [b.get("summary") for b in batches if b.get("summary")]
    merged["summary"] = "\n".join(summaries) if summaries else None
    return merged


async def _extract_batch(
    provider,
    prompt: str,
    batch: list[str],
    page_hint: str,
    report_id: int,
) -> dict:
    """Extract structured JSON from one batch of image data URLs.

    Retries up to 3 times with a short backoff. Shared by the upload and retry
    paths so both honour the multimodal model's per-request image limit.
    """
    import asyncio

    from app.providers.base import Message

    user_content: list[dict] = [
        {"type": "text", "text": f"请解析这份健康报告{page_hint}并提取结构化数据, 只提取本批图片中出现的数据, 用相同JSON格式"},
    ]
    for url in batch:
        user_content.append({"type": "image_url", "image_url": {"url": url}})
    messages = [
        Message(role="system", content=prompt),
        Message(role="user", content=user_content),
    ]
    last_err = None
    for attempt in range(3):
        try:
            response = await provider.chat(messages, temperature=0.1, max_tokens=4096)
            # P0-3: unified JSON parsing
            return parse_model_json(response.content)
        except Exception as e:
            last_err = e
            logger.warning(
                "Extraction attempt %d failed for report %s: %s", attempt + 1, report_id, type(e).__name__
            )
            if attempt < 2:
                await asyncio.sleep(2)
    raise last_err if last_err else RuntimeError("extraction failed")


async def extract_pages(provider, prompt: str, data_urls: list[str], report_id: int) -> dict:
    """Fail the entire report if any page batch fails, including during retry."""
    from app.services.extraction_rules import normalize_extraction

    batches = chunk_data_urls(data_urls)
    if not batches:
        raise ValueError("报告没有可解析的页面")
    results = []
    for index, batch in enumerate(batches):
        first = index * MAX_IMAGES_PER_ROUND + 1
        hint = f"(第{first}-{first + len(batch) - 1}页)" if len(batches) > 1 else ""
        result = await _extract_batch(provider, prompt, batch, hint, report_id)
        if not isinstance(result, dict) or not result:
            raise ValueError("报告页面解析结果为空")
        results.append(result)
    return normalize_extraction(merge_extractions(results))
