"""배치 활성 기수 제한 테스트: 비활성 기수는 읽지도 쓰지도 않고, 설정을 못 읽으면 멈춰야 합니다."""
import datetime as dt
import unittest

from scripts import export_inflow_to_bq as ex
from scripts import sync_applicants_from_db as dbs
from src import registry


def entry(course_id, cohort, active=True, db_extract=True, sheet_sync=True, ad_update=True):
    """테스트용 운영 설정 항목을 만듭니다."""
    return {
        "course_id": course_id, "course_name": course_id, "course_type": "unemployed", "cohort": cohort,
        "sheet_id": "x" * 30, "sheet_name": registry.DEFAULT_SHEET_NAME, "header_row": 4,
        "active": active, "db_extract": db_extract, "sheet_sync": sheet_sync, "ad_update": ad_update,
        "recruiting": False, "updated_at": "",
    }


class FakeQueryResult:
    """bigquery 쿼리 결과 흉내: result()가 행 목록을 돌려줍니다."""

    def __init__(self, rows=None, error=None):
        self._rows = rows or []
        self._error = error

    def result(self):
        if self._error:
            raise self._error
        return self._rows


class FakeBigQuery:
    """registry.read_entries가 쓰는 query()만 흉내 냅니다."""

    def __init__(self, rows=None, error=None):
        self._rows = rows
        self._error = error

    def query(self, sql):
        return FakeQueryResult(self._rows, self._error)


class ExportKeepsInactiveRowsTest(unittest.TestCase):
    """2.1 적재가 테이블을 통째로 덮어써도 비활성 기수 행이 지워지지 않는지 확인합니다."""

    def test_keeps_rows_of_cohorts_not_read_and_drops_targets(self):
        targets = {("ai_agent", 5)}
        existing = [
            {"snapshot_at": dt.datetime(2026, 12, 16, 1, 0, tzinfo=dt.timezone.utc), "course_id": "ai_agent",
             "course_name": "AI 에이전트", "semester": 5, "date": dt.date(2026, 12, 15), "block": "B",
             "metric": "비용", "value": 10.0},
            {"snapshot_at": dt.datetime(2026, 12, 16, 1, 0, tzinfo=dt.timezone.utc), "course_id": "data_analysis",
             "course_name": "데이터 분석", "semester": 9, "date": dt.date(2026, 11, 1), "block": "C",
             "metric": "클릭", "value": 3.0},
        ]
        kept = ex.rows_outside_targets(existing, targets)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["course_id"], "data_analysis")
        self.assertEqual(kept[0]["date"], "2026-11-01")
        self.assertEqual(set(kept[0]), {f.name for f in ex.SCHEMA})

    def test_iso_handles_none_and_plain_values(self):
        self.assertIsNone(ex._iso(None))
        self.assertEqual(ex._iso(3.5), 3.5)


class DbExtractGateTest(unittest.TestCase):
    """DB 추출은 활성이고 DB 추출이 켜진 기수의 신청만 추가합니다."""

    def test_targets_require_active_and_db_extract(self):
        entries = [
            entry("ai_agent", 5),
            entry("ai_agent", 4, active=False),
            entry("data_analysis", 10, db_extract=False),
        ]
        self.assertEqual(dbs.db_extract_targets(entries), {("ai_agent", 5)})

    def test_filter_keeps_only_target_cohorts(self):
        targets = {("ai_agent", 5)}
        db_rows = [
            {"course": "AI-AGENT", "semester": 5, "apply_id": 1},
            {"course": "AI-AGENT", "semester": 4, "apply_id": 2},
            {"course": "ENGR", "semester": 1, "apply_id": 3},
            {"course": "AI-AGENT", "semester": None, "apply_id": 4},
        ]
        kept, skipped = dbs.filter_db_rows(db_rows, targets)
        self.assertEqual([r["apply_id"] for r in kept], [1])
        self.assertEqual(skipped, 3)


class RegistryFailClosedTest(unittest.TestCase):
    """운영 설정을 못 읽거나 비어 있으면 예외로 멈춰야 합니다 (전체 기수 실행 방지)."""

    def test_empty_table_raises(self):
        with self.assertRaises(RuntimeError):
            registry.read_entries_or_raise(FakeBigQuery(rows=[]))

    def test_unreadable_table_raises(self):
        with self.assertRaises(RuntimeError):
            registry.read_entries_or_raise(FakeBigQuery(error=RuntimeError("not found")))

    def test_rows_are_returned_as_entries(self):
        class Row(dict):
            def get(self, key, default=None):
                return dict.get(self, key, default)

        row = Row({"course_id": "ai_agent", "course_name": "AI 에이전트", "course_type": "unemployed",
                   "cohort": 5, "sheet_id": "https://docs.google.com/spreadsheets/d/" + "a" * 30 + "/edit",
                   "sheet_name": "2.2 일자별 신청현황", "header_row": 4, "active": True, "db_extract": True,
                   "sheet_sync": True, "ad_update": True, "recruiting": False, "updated_at": ""})
        entries = registry.read_entries_or_raise(FakeBigQuery(rows=[row]))
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0]["active"])


if __name__ == "__main__":
    unittest.main()
