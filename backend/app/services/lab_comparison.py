"""Compare repeated lab reports of the same type side by side (历次检验对比).

Pure functions only; the route loads the rows.

Archived lab results are ``metric_records`` rows named ``lab:{report}:{item}``.
Nothing links them back to the report they came from, so three things have to be
worked out here:

* which rows came from the same report   -> ``_group_into_reports``
* which date is printed on that report   -> ``resolve_report_date``
* which names and units mean the same    -> ``item_key`` / ``type_key`` / ``unit_key``

Putting two different lab items into one row is a medical data error, while
leaving two spellings of one item apart only costs an extra row. The rules below
therefore only undo differences in typesetting. When in doubt, do not merge.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from app.core.reference_ranges import is_abnormal_value
from app.models.health import MetricRecord
from app.schemas.lab_comparison import (
    LabCell,
    LabChange,
    LabComparison,
    LabReportColumn,
    LabReportType,
    LabResult,
    LabRow,
)

# ---- Names ----

_SPACES = re.compile(r"[\s\u200b-\u200d\ufeff]+")
_GLYPHS = str.maketrans({
    **dict.fromkeys("‐‑‒–—―−", "-"),
    **dict.fromkeys("[【〔", "("),
    **dict.fromkeys("]】〕", ")"),
})
# Marks hospitals print next to an item (mutual recognition, sent out, …).
_ITEM_MARKS = "★☆▲●○◆◇■□※"
_TYPE_SUFFIX = re.compile(r"(?:检验|检查|化验|检测|测定)?(?:结果)?(?:报告单|报告|单)?$")


def split_lab_name(metric_name: str) -> tuple[str, str]:
    """``lab:{report}:{item}`` -> (report, item). The item may itself contain colons."""
    _, report, item = (metric_name.split(":", 2) + ["", ""])[:3]
    # Same fallbacks as the lab tabs on the metrics page.
    return report.strip() or "检验报告", item.strip() or "指标"


def _undo_typesetting(text: str) -> str:
    """Full/half width, spacing, dash and bracket glyphs. Never touches wording."""
    return _SPACES.sub("", unicodedata.normalize("NFKC", text)).translate(_GLYPHS)


def item_key(name: str) -> str:
    """Two items share a row only if this is equal.

    Case matters (Tg is thyroglobulin, TG is triglycerides) and so does every
    suffix (中性粒细胞% is not 中性粒细胞#). Synonyms are not merged either.
    """
    text = _undo_typesetting(name)
    return text.lstrip("*" + _ITEM_MARKS).rstrip(_ITEM_MARKS) or text


def type_key(name: str) -> str:
    """Like ``item_key``, but 血常规 and 血常规检验报告单 are the same report type."""
    text = _undo_typesetting(name)
    return _TYPE_SUFFIX.sub("", text, count=1) or text


def _pick_name(names: Iterable[str]) -> tuple[str, list[str]]:
    """(name to display, other spellings) from the spellings seen, oldest first."""
    seen = list(names)
    counts = Counter(seen)
    last_seen = {name: i for i, name in enumerate(seen)}
    display = max(counts, key=lambda n: (counts[n], last_seen[n]))
    return display, sorted(n for n in counts if n != display)


# ---- Units ----

_SUPERSCRIPTS = re.compile("[⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+")
_SUPERSCRIPT_DIGITS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
_CARETS = str.maketrans(dict.fromkeys("ˆ∧⌃˄", "^"))
_NO_UNIT = {"", "-", "--", "/", "无", "无单位", "n/a", "none", "null"}
_COUNT_WORDS = re.compile(r"个|cells?(?=/)", re.IGNORECASE)
# 10^{9}, 10(9), 10<sup>9</sup> -> 10^9
_EXPONENT_MARKUP = re.compile(r"(?:\^?[({]|<sup>)(\d{1,2})(?:[)}]|</sup>)")
# ×10^9, x10*9, 10**9, 10E9 -> 10^9
_POWER_OF_TEN = re.compile(r"^[×✕x*·•]?10(?:\^|\*{1,2}|e)\+?(\d{1,2})(?=/|$)", re.IGNORECASE)
# "109/L" is 10⁹/L whose superscript got lost. Cell counts are the only units
# that look like this, so the pattern is limited to their exponents and volumes.
_LOST_SUPERSCRIPT = re.compile(r"^[×✕xX*·•]?10(3|6|9|12)(?=/(?:L|mL|μL)$)")
_PER_BODY_SURFACE = re.compile(r"/\(?min[/·⋅・*.]1\.73m\^?2\)?$", re.IGNORECASE)
_UNIT_PART = re.compile(r"^(\d+(?:\.\d+)?)?(.*)$")

# Spellings of the same unit, looked up in lower case.
#
# Only list a spelling when it can mean nothing else. Deliberately left out:
# g/G (G/L is also printed for 10^9/L), mIU/MIU (milli or mega), IU next to U,
# and anything that needs arithmetic (g/dL vs g/L, 10^3/μL vs 10^9/L).
_UNIT_SPELLINGS = {
    "l": "L", "dl": "dL", "ml": "mL", "ul": "μL", "μl": "μL", "fl": "fL",
    "mol": "mol", "mmol": "mmol", "umol": "μmol", "μmol": "μmol", "nmol": "nmol", "pmol": "pmol",
    "kg": "kg", "mg": "mg", "ug": "μg", "μg": "μg", "mcg": "μg", "ng": "ng", "pg": "pg",
    "s": "s", "sec": "s", "秒": "s", "h": "h", "hr": "h", "小时": "h", "min": "min", "分钟": "min",
    "hp": "HP", "hpf": "HP", "高倍视野": "HP", "lp": "LP", "lpf": "LP", "低倍视野": "LP",
    "mmhg": "mmHg", "kpa": "kPa", "mosm": "mOsm", "meq": "mEq",
    "co": "CO", "coi": "COI",  # cut-off, as in S/CO
}
# Same, for units whose upper case spelling is ambiguous.
_CASED_UNIT_SPELLINGS = {
    "u": "U", "iu": "IU", "miu": "mIU", "uiu": "μIU", "uIU": "μIU", "μiu": "μIU",
    "uU": "μU", "ku": "kU", "KU": "kU",
}


def unit_key(unit: str | None) -> str:
    """Two results are comparable only if this is equal; "" means no unit given."""
    text = _SUPERSCRIPTS.sub(
        lambda m: "^" + m.group().translate(_SUPERSCRIPT_DIGITS), unit or ""
    )  # before NFKC, which would turn 10⁹ into 109
    text = _undo_typesetting(text).translate(_CARETS)
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    if text.lower() in _NO_UNIT:
        return ""
    text = _COUNT_WORDS.sub("", text)
    text = _EXPONENT_MARKUP.sub(r"^\1", text)
    text = _POWER_OF_TEN.sub(r"10^\1", text)
    text = _PER_BODY_SURFACE.sub("/min/1.73m2", text)
    text = "/".join(_unit_part(part) for part in text.split("/"))
    return _LOST_SUPERSCRIPT.sub(r"10^\1", text)


def _unit_part(part: str) -> str:
    number, word = _UNIT_PART.match(part).groups(default="")
    word = _CASED_UNIT_SPELLINGS.get(word) or _UNIT_SPELLINGS.get(word.lower(), word)
    return ("" if number == "1" else number) + word  # mm/1h is mm/h


# ---- Dates ----

_LOOSE_DATE = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")


def parse_written_date(raw: object) -> date | None:
    """The date as written on the report, without any time zone conversion."""
    if not isinstance(raw, str):
        return None
    text = unicodedata.normalize("NFKC", raw).strip()
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        pass
    # Archival rejects these spellings and stores the current time instead, but
    # the date is still readable: 2024/05/01, 2024.5.1, 2024年5月1日.
    match = _LOOSE_DATE.search(text)
    try:
        return date(*map(int, match.groups())) if match else None
    except ValueError:
        return None


@dataclass(frozen=True)
class ReportNotes:
    """What the results themselves do not say, taken from their report record."""

    written_date: date | None
    unread: frozenset[str]  # metric names of the items the model could not read


def read_report_records(
    reports: Iterable[tuple[datetime, str | None]],
) -> dict[datetime, ReportNotes]:
    """Notes on archived reports from (updated_at, confirmed_extraction) of each.

    The keys equal ``created_at`` of the results: archiving writes both tables in
    one transaction and does not touch the report record again.

    The results in an extraction are never used. The items the user unticked are
    still listed there.
    """
    notes: dict[datetime, ReportNotes] = {}
    for archived_at, extraction in reports:
        try:
            data = json.loads(extraction or "")
            notes[archived_at] = ReportNotes(
                written_date=parse_written_date(data.get("report_date")),
                unread=frozenset(
                    f"lab:{test.get('report_name')}:{test.get('test_name')}"
                    for test in data.get("lab_tests") or []
                    if test.get("value") is None
                ),
            )
        except (ValueError, AttributeError):
            continue
    return notes


def has_result(record: MetricRecord, notes: Mapping[datetime, ReportNotes]) -> bool:
    """False for an item the model could not read.

    ``value`` cannot be null, so such an item is archived as 0.0 (versions before
    2026-09-14 added the text "None"). Taken at face value it would show up as a
    low result and a drop of 100%.
    """
    text = None if record.text_value is None else record.text_value.strip()
    if record.value is None and not text:
        return False
    if text in ("", "null"):
        return False
    if record.value != 0 or text not in (None, "None"):
        return True
    report = notes.get(record.created_at)
    if report:
        return record.metric_name not in report.unread
    # The report record has been deleted. A number is flagged by its range when it
    # is archived, so a zero whose flag contradicts the range was never a number.
    # "None" may as well be a genuine finding on a report in English.
    return text is not None or bool(record.is_abnormal) == is_abnormal_value(
        0.0, record.reference_lower, record.reference_upper
    )


def resolve_report_date(measured_at: datetime, written: date | None) -> date | None:
    """The calendar date printed on a report, or None if it had no usable one.

    ``written`` is exact. The rest only matters once the user has deleted the
    report record: ``measured_at`` is midnight in whatever time zone the server
    had when the report was archived, so its UTC date is a day off east of
    Greenwich.
    """
    if written:
        return written
    if measured_at.microsecond:
        return None  # the moment of archival, stored when no date was recognised
    local = measured_at.astimezone()
    looks_like_midnight_elsewhere = (
        local.time() != time.min and measured_at.second == 0 and measured_at.minute % 15 == 0
    )
    if looks_like_midnight_elsewhere:
        # The server has moved to another zone since, e.g. from Docker (UTC) to
        # the host. +13 h lands on the right day for midnights in UTC-10 … UTC+13.
        # A time of day such as 20:00 looks the same, but the model is asked for
        # a bare date.
        return (measured_at.astimezone(timezone.utc) + timedelta(hours=13)).date()
    return local.date()


# ---- Results ----

_PLAIN_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def _finite(number: float | None) -> float | None:
    return number if number is not None and math.isfinite(number) else None


def _to_result(record: MetricRecord) -> LabResult:
    text = (record.text_value or "").strip()
    if text:
        # ``value`` is only a 0.0 placeholder here. The model sometimes returns a
        # number as a string, which is archived as text but is still a number.
        plain = unicodedata.normalize("NFKC", text).translate(_GLYPHS)
        value = _finite(float(plain)) if _PLAIN_NUMBER.fullmatch(plain) else None
    else:
        value = _finite(record.value)
        text = "数值无效"

    lower, upper = _finite(record.reference_lower), _finite(record.reference_upper)
    unit = record.unit.strip() if unit_key(record.unit) else None
    return LabResult(
        value=value,
        text=text if value is None else None,
        unit=unit,
        reference_lower=lower,
        reference_upper=upper,
        flag=_flag(value, lower, upper, record.is_abnormal),
    )


def _flag(
    value: float | None, lower: float | None, upper: float | None, stored_abnormal: bool
) -> Literal["high", "low", "abnormal"] | None:
    both_bounds = lower is not None and upper is not None
    if value is not None and not (both_bounds and lower > upper):
        if is_abnormal_value(value, lower, upper):
            return "low" if lower is not None and value < lower else "high"
        if both_bounds:
            return None  # inside the full range printed on this very report
    return "abnormal" if stored_abnormal else None


def _only_result(results: Sequence[LabResult]) -> LabResult | None:
    """The result to calculate with, or None if a report contradicts itself."""
    distinct = {(r.value, r.text, unit_key(r.unit)) for r in results}
    return results[0] if len(distinct) == 1 else None


def compare_results(
    baseline_key: str, before: Sequence[LabResult], after: Sequence[LabResult]
) -> LabChange:
    old, new = _only_result(before), _only_result(after)
    if old is None or new is None:
        return LabChange(baseline_key=baseline_key, reason="multiple")
    if old.value is None or new.value is None:
        return LabChange(baseline_key=baseline_key, reason="qualitative")
    old_unit, new_unit = unit_key(old.unit), unit_key(new.unit)
    if old_unit != new_unit:
        reason = "unit_mismatch" if old_unit and new_unit else "unit_missing"
        return LabChange(baseline_key=baseline_key, reason=reason)

    # Decimal keeps 6.8 - 6.2 at 0.6 instead of 0.5999999999999996.
    base = Decimal(str(old.value))
    delta = Decimal(str(new.value)) - base
    percent = None
    if base > 0:
        percent = float((delta / base * 100).quantize(Decimal("0.1"), ROUND_HALF_UP))
    return LabChange(baseline_key=baseline_key, delta=float(delta), percent=percent)


# ---- Reports ----


@dataclass
class _Report:
    key: str
    report_date: date | None
    archived_at: datetime
    records: list[MetricRecord]
    same_day_no: int | None = None


def _origin(record: MetricRecord) -> tuple[datetime, datetime]:
    """Identifies the report a row came from.

    Archiving writes all rows of a report in one transaction, so they share
    ``created_at`` to the microsecond. ``measured_at`` alone would merge two
    reports from the same day.
    """
    return record.measured_at, record.created_at


def _group_into_reports(
    records: Iterable[MetricRecord], notes: Mapping[datetime, ReportNotes]
) -> list[_Report]:
    """One entry per archived report, oldest first."""
    groups: dict[tuple[datetime, datetime], list[MetricRecord]] = defaultdict(list)
    for record in records:
        groups[_origin(record)].append(record)

    reports = []
    for (measured_at, archived_at), rows in groups.items():
        written = notes[archived_at].written_date if archived_at in notes else None
        reports.append(_Report(
            key="-".join(
                str(round(moment.timestamp() * 1_000_000)) for moment in (measured_at, archived_at)
            ),
            report_date=resolve_report_date(measured_at, written),
            archived_at=archived_at,
            records=rows,
        ))
    # A report without a date is placed where it was archived.
    reports.sort(key=lambda r: (r.report_date or r.archived_at.astimezone().date(), r.archived_at))

    by_date: dict[date, list[_Report]] = defaultdict(list)
    for report in reports:
        if report.report_date:
            by_date[report.report_date].append(report)
    for same_day in by_date.values():
        if len(same_day) > 1:
            for number, report in enumerate(same_day, start=1):
                report.same_day_no = number
    return reports


def _type_names(records: Iterable[MetricRecord]) -> tuple[str, list[str]]:
    """Spellings of a report type, counted once per report."""
    return _pick_name(name for _, name in dict.fromkeys(
        (_origin(r), split_lab_name(r.metric_name)[0])
        for r in sorted(records, key=_origin)
    ))


def list_report_types(records: Iterable[MetricRecord]) -> list[LabReportType]:
    """Report types on file, those with the most reports first."""
    by_type: dict[str, list[MetricRecord]] = defaultdict(list)
    for record in records:
        by_type[type_key(split_lab_name(record.metric_name)[0])].append(record)

    types = []
    for rows in by_type.values():
        name, aliases = _type_names(rows)
        origins = {_origin(r) for r in rows}
        types.append((
            -len(origins),
            -max(origins)[0].timestamp(),
            name,
            LabReportType(report_name=name, aliases=aliases, report_count=len(origins)),
        ))
    return [entry[-1] for entry in sorted(types, key=lambda t: t[:3])]


def build_comparison(
    records: Iterable[MetricRecord],
    report_name: str,
    notes: Mapping[datetime, ReportNotes],
    selected_keys: Collection[str] | None = None,
) -> LabComparison:
    """Table of one report type: a row per lab item, a column per report.

    ``records`` must be in the order they were archived (by id). Changes are
    relative to the selected reports; ``selected_keys=None`` selects all.
    """
    wanted = type_key(report_name)
    records = [r for r in records if type_key(split_lab_name(r.metric_name)[0]) == wanted]
    if not records:
        return LabComparison(report_name=report_name, aliases=[], reports=[], rows=[])

    reports = _group_into_reports(records, notes)
    selected = [r for r in reports if selected_keys is None or r.key in selected_keys]

    # Items in the order of the newest report, then those only older ones have.
    names: dict[str, list[str]] = {}
    results: dict[str, dict[str, list[LabResult]]] = defaultdict(lambda: defaultdict(list))
    for report in reversed(reports):
        for record in report.records:
            name = split_lab_name(record.metric_name)[1]
            key = item_key(name)
            names.setdefault(key, []).insert(0, name)
            results[key][report.key].append(_to_result(record))

    display_name, aliases = _type_names(records)
    chosen = {r.key for r in selected}
    return LabComparison(
        report_name=display_name,
        aliases=aliases,
        reports=[
            LabReportColumn(
                key=r.key,
                report_date=r.report_date,
                same_day_no=r.same_day_no,
                archived_at=r.archived_at,
                item_count=len({item_key(split_lab_name(x.metric_name)[1]) for x in r.records}),
                selected=r.key in chosen,
            )
            for r in reports
        ],
        rows=[
            _build_row(names[key], results[key], selected)
            for key in names
            if chosen & results[key].keys()
        ],
    )


def _build_row(
    names: list[str], by_report: Mapping[str, list[LabResult]], selected: Sequence[_Report]
) -> LabRow:
    present = [r for r in selected if r.key in by_report]

    cells = {}
    for report in present:
        # Reports from the same day, or without a date, cannot be put in order,
        # so they are never used to tell what came "before".
        baseline = None
        if report.report_date:
            earlier = [
                r for r in present if r.report_date and r.report_date < report.report_date
            ]
            baseline = earlier[-1] if earlier else None
        cells[report.key] = LabCell(
            results=by_report[report.key],
            change=compare_results(baseline.key, by_report[baseline.key], by_report[report.key])
            if baseline
            else None,
        )

    # 阴性 has no unit by nature, that alone does not make a row inconsistent.
    units = {
        unit_key(result.unit): result.unit
        for report in present
        for result in by_report[report.key]
        if result.value is not None or result.unit
    }
    name, aliases = _pick_name(names)
    return LabRow(
        name=name,
        aliases=aliases,
        unit=next(iter(units.values())) if len(units) == 1 else None,
        unit_consistent=len(units) <= 1,
        cells=cells,
    )
