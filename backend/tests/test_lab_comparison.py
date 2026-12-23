"""Tests for comparing repeated lab reports side by side."""
from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.routes import lab_comparison as route
from app.core.database import get_db
from app.core.security import require_auth
from app.main import app
from app.models.health import MetricRecord
from app.services.lab_comparison import (
    ReportNotes,
    build_comparison,
    has_result,
    item_key,
    list_report_types,
    parse_written_date,
    read_report_records,
    resolve_report_date,
    split_lab_name,
    type_key,
    unit_key,
)

UTC = timezone.utc
CBC = "10^9/L"


@pytest.fixture
def server_tz(monkeypatch):
    """Switch the time zone of the server process, as TZ does for a container."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is not available on this platform")

    def switch(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield switch
    monkeypatch.undo()
    time.tzset()


def _stored(day: str) -> datetime:
    """What archiving a report dated ``day`` leaves in the database.

    asyncpg reads a naive datetime in the server's time zone and returns UTC.
    """
    return datetime.fromisoformat(day).astimezone(UTC)


def _notes(archived_at: datetime, report_date: object = None, **values: object) -> dict[datetime, ReportNotes]:
    """Notes on a 血常规 whose report record still exists; ``values`` by item name."""
    return read_report_records([(archived_at, json.dumps({
        "report_date": report_date,
        "lab_tests": [
            {"report_name": "血常规", "test_name": name, "value": value} for name, value in values.items()
        ],
    }))])


class _Reports:
    """Builds metric_records the way confirm_report does: one transaction per report."""

    def __init__(self) -> None:
        self.records: list[MetricRecord] = []
        self.notes: dict[datetime, ReportNotes] = {}
        self._clock = datetime(2024, 12, 1, 2, 30, 15, 123456, tzinfo=UTC)

    def add(self, day: str | None, *items: dict, report: str = "血常规") -> None:
        self._clock += timedelta(hours=1, microseconds=1)
        measured_at = _stored(day) if day else self._clock
        self.notes[self._clock] = ReportNotes(date.fromisoformat(day) if day else None, frozenset())
        for item in items:
            item = dict(item)
            self.records.append(MetricRecord(
                member_id=1,
                metric_name=f"lab:{item.pop('report', report)}:{item.pop('name')}",
                measured_at=measured_at,
                created_at=self._clock,
                source_type="report",
                **item,
            ))

    def compare(self, report: str = "血常规", selected=None):
        return build_comparison(self.records, report, self.notes, selected)


def _num(name: str, value: float, unit: str | None = CBC, lower=None, upper=None, **extra) -> dict:
    return dict(name=name, value=value, unit=unit, reference_lower=lower,
                reference_upper=upper, is_abnormal=False, **extra)


def _text(name: str, text: str, unit: str | None = None, abnormal: bool = False, **extra) -> dict:
    return dict(name=name, value=0.0, text_value=text, unit=unit, is_abnormal=abnormal, **extra)


def _row(table, name: str):
    return next(r for r in table.rows if r.name == name)


def _cell(table, name: str, column: int):
    return _row(table, name).cells.get(table.reports[column].key)


class TestReportDate:
    """The column header must show the date printed on the report."""

    ZONES = ["UTC", "Asia/Shanghai", "America/Chicago", "Pacific/Auckland", "Pacific/Honolulu"]

    @pytest.mark.parametrize("written_in", ZONES)
    @pytest.mark.parametrize("read_in", ZONES)
    def test_date_survives_any_server_time_zone(self, server_tz, written_in, read_in) -> None:
        for day in ("2024-05-01", "2024-01-01", "2024-12-31"):
            server_tz(written_in)
            reports = _Reports()
            reports.add(day, _num("白细胞", 5.0))
            server_tz(read_in)
            assert reports.compare().reports[0].report_date == date.fromisoformat(day)
            # The user deleted the report record and kept the results.
            reports.notes.clear()
            assert reports.compare().reports[0].report_date == date.fromisoformat(day)

    @pytest.mark.parametrize("moment", ["21:47:10", "20:20:00", "20:15:30"])
    def test_time_of_day_on_a_report_does_not_move_the_date(self, server_tz, moment) -> None:
        server_tz("America/Chicago")
        assert resolve_report_date(_stored(f"2024-05-01T{moment}"), None) == date(2024, 5, 1)

    def test_report_without_a_date_is_not_given_the_archival_date(self) -> None:
        archived_at = datetime(2024, 5, 3, 8, 15, 42, 98765, tzinfo=UTC)
        assert resolve_report_date(archived_at, None) is None

    @pytest.mark.parametrize("raw", ["2024/05/01", "2024.5.1", "2024年5月1日", "２０２４年５月１日 08:30"])
    def test_date_the_archival_could_not_parse_is_read_from_the_report(self, raw) -> None:
        archived_at = datetime(2024, 6, 9, 8, 15, 42, 98765, tzinfo=UTC)
        written = _notes(archived_at, raw)[archived_at].written_date
        assert resolve_report_date(archived_at, written) == date(2024, 5, 1)

    @pytest.mark.parametrize("raw", [None, "", "不详", "2024年5月", "2024-13-45", 20240501])
    def test_unreadable_dates(self, raw) -> None:
        assert parse_written_date(raw) is None

    @pytest.mark.parametrize("extraction", [None, "", "{oops", "[]", '{"lab_tests": ["x"]}'])
    def test_broken_extraction_is_ignored(self, extraction) -> None:
        assert read_report_records([(datetime(2024, 5, 3, tzinfo=UTC), extraction)]) == {}


class TestNames:
    def test_item_may_contain_colons(self) -> None:
        assert split_lab_name("lab:血常规:白细胞") == ("血常规", "白细胞")
        assert split_lab_name("lab:凝血功能:国际标准化比值:INR") == ("凝血功能", "国际标准化比值:INR")

    @pytest.mark.parametrize("a, b", [
        ("白细胞计数（WBC）", "白细胞计数(WBC)"),
        ("白细胞 计数", "白细胞计数"),
        ("★白细胞计数", "白细胞计数"),
        ("*白细胞计数", "白细胞计数"),
        ("Ｄ－二聚体", "D-二聚体"),
        ("γ–谷氨酰转移酶", "γ-谷氨酰转移酶"),
        ("凝血因子Ⅷ", "凝血因子VIII"),
    ])
    def test_typesetting_differences_share_a_row(self, a, b) -> None:
        assert item_key(a) == item_key(b)

    @pytest.mark.parametrize("a, b", [
        ("中性粒细胞%", "中性粒细胞#"),
        ("中性粒细胞%", "中性粒细胞"),
        ("中性粒细胞#", "中性粒细胞"),
        ("中性粒细胞百分比", "中性粒细胞绝对值"),
        ("中性粒细胞(NEUT%)", "中性粒细胞(NEUT#)"),
        ("Tg", "TG"),
        ("PaO2", "PAO2"),
        ("总胆红素", "直接胆红素"),
        ("乙肝表面抗原", "乙肝表面抗体"),
        ("抗体(IgG)", "抗体(IgM)"),
        ("甲胎蛋白", "甲胎蛋白(AFP-L3)"),
        ("游离T3", "T3"),
        ("25-羟维生素D3", "25-羟维生素D2"),
        ("红细胞", "红细胞压积"),
        ("红细胞分布宽度-SD", "红细胞分布宽度-CV"),
        ("肌酸激酶", "肌酸激酶同工酶"),
        ("白细胞", "白细胞酯酶"),
        # Synonyms stay apart too: guessing wrong is worse than an extra row.
        ("白细胞", "WBC"),
    ])
    def test_different_items_never_share_a_row(self, a, b) -> None:
        assert item_key(a) != item_key(b)

    def test_name_made_of_marks_only_is_kept(self) -> None:
        assert item_key("※") == "※"

    @pytest.mark.parametrize("name", [
        "血常规", " 血 常 规 ", "血常规检验", "血常规检查", "血常规报告单", "血常规检验报告单", "血常规化验单",
    ])
    def test_same_report_type(self, name) -> None:
        assert type_key(name) == "血常规"

    @pytest.mark.parametrize("a, b", [
        ("血常规", "尿常规"),
        ("肝功能", "肾功能"),
        ("血常规", "血常规五分类"),
        ("乙肝五项定性", "乙肝五项定量"),
        ("检验报告单", "血常规"),
    ])
    def test_different_report_types(self, a, b) -> None:
        assert type_key(a) != type_key(b)


class TestUnits:
    @pytest.mark.parametrize("spellings", [
        ["10^9/L", "×10^9/L", "x10^9/L", "X10⁹/L", "10⁹/L", "10*9/L", "×10*9/L", "*10^9/L", "10**9/L",
         "10E9/L", "10^9/l", "10^9 / L", "（10^9/L）", "109/L", "×109/L", "10ˆ9/L", "10^9个/L",
         "10^{9}/L", "10^(9)/L", "×10(9)/L", "10<sup>9</sup>/L"],
        ["10^12/L", "×10¹²/L", "1012/L", "10*12/l"],
        ["10^3/μL", "10^3/uL", "×10³/µl"],
        ["10^4/μL", "×10⁴/μL", "10*4/ul"],
        ["μmol/L", "umol/L", "µmol/l", "UMOL/L"],
        ["mmol/L", "mmol/l", "MMOL/L", "ｍｍｏｌ／Ｌ"],
        ["μg/mL", "ug/ml", "mcg/mL", "UG/ML"],
        ["mL/min/1.73m²", "ml/min/1.73m2", "mL/min/1.73m^2", "mL/(min·1.73m²)", "ml/min/1.73㎡",
         "mL/min/1.73m<sup>2</sup>"],
        ["S/CO", "s/co", "S/Co"],
        ["COI", "coi"],
        ["mEq/L", "meq/L"],
        ["μIU/mL", "uIU/ml", "µIU/mL"],
        ["U/L", "u/l"],
        ["g/L", "g/l"],
        ["fL", "fl", "FL"],
        ["%", "％"],
        ["s", "S", "秒", "sec"],
        ["mm/h", "mm/H", "mm/hr", "mm/1h"],
        ["mg/24h", "mg/24hr", "mg/24小时"],
        ["/HP", "个/HP", "/HPF", "/高倍视野"],
        ["/μL", "个/uL", "cells/μl"],
        [None, "", " ", "-", "—", "/", "无"],
    ])
    def test_spellings_of_one_unit(self, spellings) -> None:
        assert len({unit_key(s) for s in spellings}) == 1

    @pytest.mark.parametrize("a, b", [
        ("g/L", "g/dL"),
        ("g/L", "mg/L"),
        ("mmol/L", "mg/dL"),
        ("mmol/L", "μmol/L"),
        ("10^9/L", "10^12/L"),
        ("10^9/L", "10^6/L"),
        ("10^9/L", "10^3/μL"),  # equal in size, but recognising that is a conversion
        ("G/L", "g/L"),  # G/L is also used for 10^9/L
        ("G/L", "10^9/L"),
        ("U/L", "IU/L"),
        ("mIU/L", "μIU/mL"),
        ("mIU/L", "MIU/L"),
        ("%", "10^9/L"),
        ("/HP", "/LP"),
        ("/HP", "/μL"),
        ("%", None),
        ("mg/24h", "mg/L"),
    ])
    def test_different_units(self, a, b) -> None:
        assert unit_key(a) != unit_key(b)


class TestResults:
    @pytest.mark.parametrize("value, lower, upper, stored, expected", [
        (10.2, 3.5, 9.5, True, "high"),
        (3.1, 3.5, 9.5, True, "low"),
        (3.5, 3.5, 9.5, False, None),
        (9.5, 3.5, 9.5, False, None),
        (6.0, None, 5.2, True, "high"),  # ranges with one bound
        (0.8, 1.0, None, True, "low"),
        (1.2, 1.0, None, False, None),
        (6.0, None, None, False, None),
        (6.0, None, None, True, "abnormal"),
        (6.0, 3.5, 9.5, True, None),  # this report's own range wins over the flag
        (6.0, 9.5, 3.5, True, "abnormal"),  # a reversed range tells no direction
    ])
    def test_flag_follows_the_range_of_that_report(self, value, lower, upper, stored, expected) -> None:
        reports = _Reports()
        reports.add("2024-05-01", {**_num("白细胞", value, CBC, lower, upper), "is_abnormal": stored})
        result = _cell(reports.compare(), "白细胞", 0).results[0]
        assert (result.flag, result.reference_lower, result.reference_upper) == (expected, lower, upper)

    def test_each_report_is_judged_by_its_own_range(self) -> None:
        reports = _Reports()
        reports.add("2024-03-01", _num("白细胞", 9.8, CBC, 4.0, 10.0))
        reports.add("2024-05-01", _num("白细胞", 9.8, CBC, 3.5, 9.5))
        table = reports.compare()
        assert [_cell(table, "白细胞", i).results[0].flag for i in (0, 1)] == [None, "high"]

    def test_qualitative_result_is_never_the_zero_placeholder(self) -> None:
        reports = _Reports()
        reports.add("2024-03-01", _text("尿蛋白", "阴性"), _text("颜色", "淡黄色"), report="尿常规")
        reports.add("2024-05-01", _text("尿蛋白", "2+", abnormal=True), _text("颜色", "淡黄色"), report="尿常规")
        table = reports.compare("尿常规")
        before, after = _cell(table, "尿蛋白", 0), _cell(table, "尿蛋白", 1)
        assert (before.results[0].text, before.results[0].value, before.results[0].flag) == ("阴性", None, None)
        assert (after.results[0].text, after.results[0].value, after.results[0].flag) == ("2+", None, "abnormal")
        assert (after.change.reason, after.change.delta) == ("qualitative", None)

    def test_number_archived_as_text_is_still_a_number(self) -> None:
        reports = _Reports()
        reports.add("2024-03-01", _num("白细胞", 5.0))
        reports.add("2024-05-01", {**_text("白细胞", "10.5", CBC), "reference_lower": 3.5, "reference_upper": 9.5})
        cell = _cell(reports.compare(), "白细胞", 1)
        assert (cell.results[0].value, cell.results[0].text, cell.results[0].flag) == (10.5, None, "high")
        assert cell.change.delta == 5.5

    @pytest.mark.parametrize("text", ["<0.5", ">1000", "0-3", "1:80", "+1", "1+", "5.2↑", "1 2"])
    def test_text_that_only_resembles_a_number_stays_text(self, text) -> None:
        reports = _Reports()
        reports.add("2024-05-01", _text("白细胞", text))
        result = _cell(reports.compare(), "白细胞", 0).results[0]
        assert (result.value, result.text) == (None, text)

    def test_invalid_number_does_not_break_the_response(self) -> None:
        reports = _Reports()
        reports.add("2024-05-01", _num("白细胞", float("nan"), CBC, float("-inf"), 9.5), _num("红细胞", 4.5))
        table = reports.compare()
        assert _cell(table, "白细胞", 0).results[0].text == "数值无效"
        json.dumps(table.model_dump(mode="json"), allow_nan=False)


class TestUnreadResults:
    """The model returns null for a result it cannot read; that is archived as 0.0."""

    ARCHIVED_AT = datetime(2024, 5, 2, 9, 0, 0, 5, tzinfo=UTC)

    def _zero(self, name: str = "白细胞", text: str | None = None, lower=3.5, upper=9.5, abnormal=False) -> MetricRecord:
        return MetricRecord(metric_name=f"lab:血常规:{name}", value=0.0, text_value=text,
                            reference_lower=lower, reference_upper=upper, is_abnormal=abnormal,
                            measured_at=self.ARCHIVED_AT, created_at=self.ARCHIVED_AT)

    def test_missing_result_is_told_apart_from_a_real_zero(self) -> None:
        notes = _notes(self.ARCHIVED_AT, 白细胞=None, 嗜碱性粒细胞=0)
        assert not has_result(self._zero("白细胞"), notes)
        assert has_result(self._zero("嗜碱性粒细胞", lower=0, upper=0.06), notes)
        # Versions before 2026-09-14 copied the model's flag, right or wrong.
        assert has_result(self._zero("嗜碱性粒细胞", lower=0.01, abnormal=False), notes)

    def test_missing_result_on_another_report_of_the_same_day(self) -> None:
        later = self.ARCHIVED_AT + timedelta(seconds=1)
        notes = _notes(self.ARCHIVED_AT, 白细胞=None) | _notes(later, 白细胞=0)
        record = self._zero(abnormal=True)
        record.created_at = later
        assert has_result(record, notes)

    def test_other_value_of_the_same_item_is_kept(self) -> None:
        record = self._zero()
        record.value = 6.2
        assert has_result(record, _notes(self.ARCHIVED_AT, 白细胞=None))

    @pytest.mark.parametrize("lower, upper, abnormal, expected", [
        (3.5, 9.5, False, False),  # a real zero would have been flagged as low
        (3.5, 9.5, True, True),
        (3.5, None, False, False),
        (0.0, 0.06, False, True),  # cannot be told apart, shown as archived
        (0.0, 0.06, True, False),
        (None, None, False, True),
    ])
    def test_report_record_was_deleted(self, lower, upper, abnormal, expected) -> None:
        record = self._zero(lower=lower, upper=upper, abnormal=abnormal)
        assert has_result(record, {}) is expected

    @pytest.mark.parametrize("text, expected", [
        ("", False), (" ", False), ("null", False), ("阴性", True), ("-", True), ("0", True),
    ])
    def test_empty_text_is_not_a_result(self, text, expected) -> None:
        assert has_result(self._zero(text=text), {}) is expected

    def test_none_is_a_result_unless_the_report_says_otherwise(self) -> None:
        # Versions before 2026-09-14 archived null as "None", but a report in
        # English may really say "Bacteria: None".
        record = self._zero(text="None")
        assert not has_result(record, _notes(self.ARCHIVED_AT, 白细胞=None))
        assert has_result(record, _notes(self.ARCHIVED_AT, 白细胞="None"))
        assert has_result(record, {})


class TestChange:
    def _change(self, before: dict, after: dict):
        reports = _Reports()
        reports.add("2024-03-01", before)
        reports.add("2024-05-01", after)
        table = reports.compare()
        first, second = _cell(table, "白细胞", 0), _cell(table, "白细胞", 1)
        assert first.change is None
        assert second.change.baseline_key == table.reports[0].key
        return second.change

    @pytest.mark.parametrize("before, after, delta, percent", [
        (6.2, 6.8, 0.6, 9.7),
        (6.8, 6.2, -0.6, -8.8),
        (5.0, 5.0, 0.0, 0.0),
        (0.1, 0.3, 0.2, 200.0),
        (0.0, 1.5, 1.5, None),  # no percentage of nothing
        (-2.0, 1.0, 3.0, None),  # base excess can be negative
    ])
    def test_difference_and_percentage(self, before, after, delta, percent) -> None:
        change = self._change(_num("白细胞", before), _num("白细胞", after))
        assert (change.delta, change.percent, change.reason) == (delta, percent, None)

    @pytest.mark.parametrize("before, after, reason", [
        ("×10^9/L", "10^9/L", None),
        (None, "-", None),
        ("g/L", "g/dL", "unit_mismatch"),
        ("g/L", None, "unit_missing"),
        ("", "g/L", "unit_missing"),
    ])
    def test_units_must_be_comparable(self, before, after, reason) -> None:
        change = self._change(_num("白细胞", 6.2, before), _num("白细胞", 6.8, after))
        assert change.reason == reason
        assert (change.delta, change.percent) == ((None, None) if reason else (0.6, 9.7))

    def test_number_after_text_is_not_calculated(self) -> None:
        change = self._change(_text("白细胞", "<0.5", CBC), _num("白细胞", 6.8))
        assert (change.reason, change.delta) == ("qualitative", None)


class TestTable:
    def test_missing_item_and_older_baseline(self) -> None:
        reports = _Reports()
        reports.add("2024-01-10", _num("白细胞", 5.0), _num("C反应蛋白", 8.0, "mg/L"))
        reports.add("2024-03-01", _num("白细胞", 6.0))
        reports.add("2024-05-01", _num("白细胞", 7.0), _num("C反应蛋白", 2.0, "mg/L"))
        table = reports.compare()
        assert [str(r.report_date) for r in table.reports] == ["2024-01-10", "2024-03-01", "2024-05-01"]
        assert _cell(table, "C反应蛋白", 1) is None
        change = _cell(table, "C反应蛋白", 2).change
        assert (change.baseline_key, change.delta) == (table.reports[0].key, -6.0)
        assert _cell(table, "白细胞", 2).change.baseline_key == table.reports[1].key

    def test_reports_are_ordered_by_report_date_not_by_upload(self) -> None:
        reports = _Reports()
        reports.add("2024-05-01", _num("白细胞", 7.0))
        reports.add("2024-01-10", _num("白细胞", 5.0))
        table = reports.compare()
        assert [str(r.report_date) for r in table.reports] == ["2024-01-10", "2024-05-01"]
        assert _cell(table, "白细胞", 1).change.delta == 2.0

    def test_two_reports_on_one_day_keep_both_values(self) -> None:
        reports = _Reports()
        reports.add("2024-03-01", _num("白细胞", 5.0))
        reports.add("2024-05-01", _num("白细胞", 7.0))
        reports.add("2024-05-01", _num("白细胞", 8.0), _num("血小板", 200))
        reports.add("2024-06-01", _num("白细胞", 6.0))
        table = reports.compare()
        assert [r.same_day_no for r in table.reports] == [None, 1, 2, None]
        assert [_cell(table, "白细胞", i).results[0].value for i in range(4)] == [5.0, 7.0, 8.0, 6.0]
        # Which of the two came first is unknown, so they are not compared to each other.
        changes = [_cell(table, "白细胞", i).change for i in (1, 2, 3)]
        assert [c.delta for c in changes] == [2.0, 3.0, -2.0]
        assert [c.baseline_key for c in changes] == [table.reports[i].key for i in (0, 0, 2)]

    def test_item_listed_twice_in_one_report(self) -> None:
        reports = _Reports()
        reports.add("2024-03-01", _num("红细胞", 12, "/μL"), _text("红细胞", "0-3", "/HP"))
        reports.add("2024-05-01", _num("红细胞", 15, "/μL"))
        table = reports.compare()
        assert len(_cell(table, "红细胞", 0).results) == 2
        assert (_cell(table, "红细胞", 1).change.reason, _cell(table, "红细胞", 1).change.delta) == ("multiple", None)

    def test_exact_duplicate_does_not_block_the_change(self) -> None:
        reports = _Reports()
        reports.add("2024-03-01", _num("白细胞", 5.0), _num("白细胞", 5.0, "×10^9/L"))
        reports.add("2024-05-01", _num("白细胞", 6.0))
        table = reports.compare()
        assert len(_cell(table, "白细胞", 0).results) == 2
        assert _cell(table, "白细胞", 1).change.delta == 1.0

    def test_undated_report_is_shown_but_not_used_for_changes(self) -> None:
        reports = _Reports()
        reports.add("2024-03-01", _num("白细胞", 5.0))
        reports.add(None, _num("白细胞", 9.0))  # archived in December 2024
        reports.add("2025-02-01", _num("白细胞", 6.0))
        table = reports.compare()
        assert [r.report_date for r in table.reports] == [date(2024, 3, 1), None, date(2025, 2, 1)]
        assert _cell(table, "白细胞", 1).results[0].value == 9.0
        assert _cell(table, "白细胞", 1).change is None
        assert _cell(table, "白细胞", 2).change.baseline_key == table.reports[0].key

    def test_selection_recalculates_the_changes(self) -> None:
        reports = _Reports()
        reports.add("2024-01-10", _num("白细胞", 5.0))
        reports.add("2024-03-01", _num("白细胞", 6.0), _num("血小板", 200))
        reports.add("2024-05-01", _num("白细胞", 7.5))
        keys = [r.key for r in reports.compare().reports]
        table = reports.compare(selected=[keys[0], keys[2], "unknown"])
        assert [r.selected for r in table.reports] == [True, False, True]
        assert [row.name for row in table.rows] == ["白细胞"]
        assert set(table.rows[0].cells) == {keys[0], keys[2]}
        assert table.rows[0].cells[keys[2]].change.delta == 2.5
        assert reports.compare(selected=[]).rows == []

    def test_rows_follow_the_newest_report(self) -> None:
        reports = _Reports()
        reports.add("2024-03-01", _num("网织红细胞", 1.0), _num("血小板", 200), _num("白细胞", 5.0))
        reports.add("2024-05-01", _num("白细胞", 7.0), _num("血小板", 210))
        assert [r.name for r in reports.compare().rows] == ["白细胞", "血小板", "网织红细胞"]

    def test_unit_is_shown_once_only_when_the_whole_row_shares_it(self) -> None:
        reports = _Reports()
        reports.add("2024-03-01", _num("白细胞", 5, "×10^9/L"), _num("血红蛋白", 140, "g/L"),
                    _text("C反应蛋白", "阴性"), _num("酸碱度", 6.0, None))
        reports.add("2024-05-01", _num("白细胞", 6, "10^9/L"), _num("血红蛋白", 14, "g/dL"),
                    _num("C反应蛋白", 3, "mg/L"), _num("酸碱度", 6.5, "-"))
        table = reports.compare()
        assert {r.name: (r.unit, r.unit_consistent) for r in table.rows} == {
            "白细胞": ("10^9/L", True),
            "血红蛋白": (None, False),
            "C反应蛋白": ("mg/L", True),
            "酸碱度": (None, True),
        }

    def test_spellings_are_merged_and_disclosed(self) -> None:
        reports = _Reports()
        reports.add("2024-01-10", _num("★白细胞(WBC)", 5.0), report="血常规检验")
        reports.add("2024-03-01", _num("白细胞（WBC）", 6.0))
        reports.add("2024-05-01", _num("白细胞（WBC）", 7.0))
        reports.add("2024-05-01", _num("白细胞", 9.0), report="尿常规")
        table = reports.compare("血常规检验")
        assert (table.report_name, table.aliases) == ("血常规", ["血常规检验"])
        assert [(r.name, r.aliases, len(r.cells)) for r in table.rows] == [
            ("白细胞（WBC）", ["★白细胞(WBC)"], 3),
        ]

    def test_no_reports(self) -> None:
        table = build_comparison([], "血常规", {})
        assert (table.report_name, table.reports, table.rows) == ("血常规", [], [])

    def test_single_report(self) -> None:
        reports = _Reports()
        reports.add("2024-05-01", _num("白细胞", 5.0), _num("血小板", 200))
        table = reports.compare()
        assert [r.item_count for r in table.reports] == [2]
        assert all(cell.change is None for row in table.rows for cell in row.cells.values())


class TestReportTypes:
    def test_types_with_most_reports_first(self) -> None:
        reports = _Reports()
        reports.add("2024-01-10", _num("白细胞", 5.0), _num("血小板", 200), report="血常规化验单")
        reports.add("2024-03-01", _num("白细胞", 6.0), _num("谷丙转氨酶", 20, "U/L", report="肝功能"))
        reports.add("2024-03-01", _num("白细胞", 6.5))  # same day, separate report
        reports.add("2024-05-01", _num("肌酐", 70, "μmol/L"), report="肾功能")
        assert [t.model_dump() for t in list_report_types(reports.records)] == [
            {"report_name": "血常规", "aliases": ["血常规化验单"], "report_count": 3},
            {"report_name": "肾功能", "aliases": [], "report_count": 1},
            {"report_name": "肝功能", "aliases": [], "report_count": 1},
        ]

    def test_nothing_on_file(self) -> None:
        assert list_report_types([]) == []


class _FakeResult(list):
    def scalars(self):
        return self

    def first(self):
        return self[0] if self else None

    def all(self):
        return list(self)


class _FakeDB:
    """Answers the three queries of the route and remembers them."""

    def __init__(self, member_exists: bool = True, records=(), report_records=()) -> None:
        self.member_exists = member_exists
        self.records = records
        self.report_records = report_records
        self.statements: list[str] = []

    async def execute(self, stmt):
        sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        self.statements.append(sql)
        if "FROM family_members" in sql:
            return _FakeResult([7] if self.member_exists else [])
        if "FROM metric_records" in sql:
            return _FakeResult(self.records)
        return _FakeResult(self.report_records)


@pytest.fixture
def client():
    """HTTP client that talks to a fake database and skips authentication."""
    def use(db: _FakeDB) -> TestClient:
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[require_auth] = lambda: None
        return TestClient(app)

    yield use
    app.dependency_overrides.clear()


class TestRoute:
    @pytest.mark.asyncio
    async def test_unknown_or_deleted_member_is_404(self) -> None:
        for call in (
            lambda db: route.list_lab_report_types(7, db=db),
            lambda db: route.compare_lab_reports(7, report_name="血常规", report_keys=None, db=db),
        ):
            db = _FakeDB(member_exists=False)
            with pytest.raises(HTTPException) as error:
                await call(db)
            assert error.value.status_code == 404
            assert "is_deleted IS false" in db.statements[0]
            assert len(db.statements) == 1  # nothing else was read

    def test_only_reads_lab_results_of_this_member(self, client) -> None:
        db = _FakeDB()
        assert client(db).get("/api/v1/members/7/lab-comparison", params={"report_name": "血常规"}).json() == {
            "report_name": "血常规", "aliases": [], "reports": [], "rows": [],
        }
        _, metrics, reports = db.statements
        assert "metric_records.member_id = 7" in metrics and "LIKE 'lab:%'" in metrics
        assert "report_records.member_id = 7" in reports and "report_records.status = 'archived'" in reports

    def test_response_carries_plain_dates(self, client) -> None:
        # Archived by a server in Shanghai: 2024-05-01 is stored as 04-30 16:00 UTC.
        measured_at = datetime(2024, 4, 30, 16, tzinfo=UTC)
        record = MetricRecord(
            member_id=7, metric_name="lab:血常规:白细胞", value=6.2, unit=CBC, is_abnormal=False,
            measured_at=measured_at, created_at=datetime(2024, 5, 2, 9, 0, 0, 5, tzinfo=UTC),
        )
        unread = MetricRecord(
            member_id=7, metric_name="lab:尿常规:尿蛋白", value=0.0, is_abnormal=False,
            measured_at=measured_at, created_at=record.created_at,
        )
        extraction = json.dumps({"report_date": "2024-05-01", "lab_tests": [
            {"report_name": "尿常规", "test_name": "尿蛋白", "value": None},
        ]})
        api = client(_FakeDB(
            records=[record, unread], report_records=[(record.created_at, extraction)],
        ))
        assert api.get("/api/v1/members/7/lab-comparison/types").json() == [
            {"report_name": "血常规", "aliases": [], "report_count": 1},
        ]
        body = api.get("/api/v1/members/7/lab-comparison", params={"report_name": "血常规"}).json()
        assert body["reports"][0]["report_date"] == "2024-05-01"
        key = body["reports"][0]["key"]
        assert body["rows"][0]["cells"][key]["results"][0]["value"] == 6.2
        assert api.get(
            "/api/v1/members/7/lab-comparison", params={"report_name": "血常规", "report_keys": ["x"]}
        ).json()["rows"] == []

    def test_requires_authentication(self) -> None:
        for path in ("lab-comparison/types", "lab-comparison?report_name=血常规"):
            assert TestClient(app).get(f"/api/v1/members/7/{path}").status_code == 401
