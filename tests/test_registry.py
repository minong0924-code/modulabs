"""운영 설정 레지스트리(src/registry.py) 단위 테스트"""
import unittest

from src import registry as r


class ParseSheetIdTest(unittest.TestCase):
    """시트 URL/ID 파싱"""

    def test_url_and_plain_id(self):
        """URL에서 ID를 꺼내고, ID만 있으면 그대로 쓴다"""
        url = "https://docs.google.com/spreadsheets/d/1q2p_3aeQtPJdGhRG_25B5BkONE8EsTbTca3iuQ4u2hk/edit?gid=1"
        self.assertEqual(r.parse_sheet_id(url), "1q2p_3aeQtPJdGhRG_25B5BkONE8EsTbTca3iuQ4u2hk")
        self.assertEqual(r.parse_sheet_id("1q2p_3aeQtPJdGhRG_25B5BkONE8EsTbTca3iuQ4u2hk"),
                         "1q2p_3aeQtPJdGhRG_25B5BkONE8EsTbTca3iuQ4u2hk")

    def test_invalid_returns_empty(self):
        """형식이 맞지 않으면 빈 문자열"""
        self.assertEqual(r.parse_sheet_id("hello"), "")


class ValuesToEntriesTest(unittest.TestCase):
    """시트 값 → 항목 변환"""

    def test_flags_and_defaults(self):
        """체크 값은 bool로, 빈 단계 값은 기본값(켜짐)으로 읽는다"""
        values = [r.COLUMNS,
                  ["ai_agent", "AI에이전트", "unemployed", "5", "https://docs.google.com/spreadsheets/d/1q2p_3aeQtPJdGhRG_25B5BkONE8EsTbTca3iuQ4u2hk/edit",
                   "", "4", "TRUE", "FALSE", "", "TRUE", "TRUE", "", ""],
                  ["", "", "", "", "", "", "", "", "", "", "", "", ""]]
        entries = r.values_to_entries(values)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["cohort"], 5)
        self.assertEqual(e["sheet_name"], r.DEFAULT_SHEET_NAME)
        self.assertTrue(e["active"])
        self.assertFalse(e["db_extract"])
        self.assertTrue(e["sheet_sync"])  # 빈 값 -> 기본 True


class ApplyRegistryTest(unittest.TestCase):
    """시트 항목을 COURSES·RECRUITING에 반영"""

    def setUp(self):
        self.courses = {"ai_agent": {"name": "AI에이전트", "type": "unemployed", "cohorts": {
            4: {"sheet_id": "OLD4", "sheet_name": "2.2 일자별 신청현황", "header_row": 4}}}}
        self.recruiting = [("ai_agent", 4)]

    def entry(self, **kw):
        base = {"course_id": "ai_agent", "course_name": "AI에이전트", "course_type": "unemployed", "cohort": 5,
                "sheet_id": "NEW5", "sheet_name": "2.2 일자별 신청현황", "header_row": 4, "active": True,
                "db_extract": True, "sheet_sync": True, "ad_update": True, "recruiting": True, "updated_at": ""}
        base.update(kw)
        return base

    def test_new_cohort_added_and_recruiting_replaced(self):
        """새 기수가 추가되고 모집 중 목록이 시트 기준으로 바뀐다"""
        r.apply_registry(self.courses, self.recruiting, [self.entry(), self.entry(cohort=4, sheet_id="OLD4", recruiting=False)])
        self.assertIn(5, self.courses["ai_agent"]["cohorts"])
        self.assertEqual(self.recruiting, [("ai_agent", 5)])

    def test_inactive_cohort_skips_steps(self):
        """비활성 기수는 모든 작업 단계가 꺼진다"""
        r.apply_registry(self.courses, self.recruiting, [self.entry(active=False)])
        self.assertFalse(r.is_active("ai_agent", 5))
        self.assertFalse(r.step_enabled("ai_agent", 5, "sheet_sync"))
        self.assertEqual(self.recruiting, [])

    def test_step_toggle(self):
        """단계별 토글이 개별로 반영된다"""
        r.apply_registry(self.courses, self.recruiting, [self.entry(db_extract=False)])
        self.assertFalse(r.step_enabled("ai_agent", 5, "db_extract"))
        self.assertTrue(r.step_enabled("ai_agent", 5, "ad_update"))

    def test_unknown_cohort_defaults_to_active(self):
        """시트에 없는 기수는 기본적으로 활성으로 본다"""
        r.apply_registry(self.courses, self.recruiting, [self.entry()])
        self.assertTrue(r.is_active("ai_data_intel", 3))

    def test_seed_entries_roundtrip(self):
        """정적 설정을 항목으로 바꾼 뒤 다시 값으로 바꿔도 같은 기수 목록이 된다"""
        seeds = r.seed_entries(self.courses, self.recruiting)
        values = r.entries_to_values(seeds)
        back = r.values_to_entries(values)
        self.assertEqual({(e["course_id"], e["cohort"]) for e in back}, {("ai_agent", 4)})
        self.assertTrue(back[0]["recruiting"])


class CourseStepTest(unittest.TestCase):
    """과정 단위 단계 판단"""

    def test_course_enabled_if_any_cohort_enabled(self):
        """기수 중 하나라도 켜져 있으면 과정 단위로 실행하고, 시트에 없는 과정은 실행한다"""
        courses = {"ai_agent": {"name": "AI에이전트", "type": "unemployed", "cohorts": {
            4: {"sheet_id": "A", "sheet_name": "2.2 일자별 신청현황", "header_row": 4}}}}
        entries = r.seed_entries(courses, [])
        entries[0]["active"] = False
        entries[0]["recruiting"] = False
        r.apply_registry(courses, [], entries)
        self.assertFalse(r.course_step_enabled("ai_agent", "db_extract"))
        self.assertTrue(r.course_step_enabled("unknown_course", "db_extract"))


if __name__ == "__main__":
    unittest.main()
