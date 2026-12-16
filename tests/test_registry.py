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

    def test_seed_entries_from_static_config(self):
        """정적 설정을 항목으로 바꿀 때 모집 중 기수만 활성·모집 중으로 표시된다"""
        seeds = r.seed_entries(self.courses, [("ai_agent", 4)])
        self.assertEqual(len(seeds), 1)
        self.assertTrue(seeds[0]["active"])
        self.assertTrue(seeds[0]["recruiting"])
        self.assertTrue(seeds[0]["db_extract"])


class ManageEntriesTest(unittest.TestCase):
    """저장 전 정리·추가·삭제"""

    def entry(self, **kw):
        base = {"course_id": "ai_agent", "course_name": "AI에이전트", "course_type": "unemployed", "cohort": 6,
                "sheet_id": "S6", "sheet_name": r.DEFAULT_SHEET_NAME, "header_row": 4, "active": True,
                "db_extract": True, "sheet_sync": True, "ad_update": True, "recruiting": True, "updated_at": ""}
        base.update(kw)
        return base

    def test_inactive_turns_off_steps(self):
        """비활성으로 바꾸면 작업 단계와 모집 중 설정도 실제로 꺼진다"""
        clean, notes, errors = r.normalize_entries([self.entry(active=False)])
        self.assertFalse(any(clean[0][name] for name in (*r.STEPS, "recruiting")))
        self.assertEqual(len(notes), 1)
        self.assertEqual(errors, [])

    def test_active_requires_sheet(self):
        """활성 기수는 시트 ID가 있어야 저장된다"""
        _, _, errors = r.normalize_entries([self.entry(sheet_id="")])
        self.assertEqual(len(errors), 1)

    def test_upsert_and_delete(self):
        """같은 기수는 덮어쓰고, 삭제는 키로 지운다"""
        entries = [self.entry(sheet_id="OLD")]
        entries = r.upsert_entry(entries, self.entry(sheet_id="NEW"))
        self.assertEqual([e["sheet_id"] for e in entries], ["NEW"])
        self.assertEqual(r.delete_entries(entries, {("ai_agent", 6)}), [])

    def test_deleted_cohort_removed_from_courses(self):
        """레지스트리에서 지운 기수는 과정 목록에서도 빠진다"""
        courses = {"ai_agent": {"name": "AI에이전트", "type": "unemployed", "cohorts": {
            4: {"sheet_id": "A", "sheet_name": "2.2 일자별 신청현황", "header_row": 4},
            5: {"sheet_id": "B", "sheet_name": "2.2 일자별 신청현황", "header_row": 4}}}}
        r.apply_registry(courses, [], [self.entry(course_id="ai_agent", cohort=5, sheet_id="B")])
        self.assertEqual(list(courses["ai_agent"]["cohorts"]), [5])

    def test_empty_entries_keep_static(self):
        """설정 목록이 비어 있으면 정적 설정을 건드리지 않는다"""
        courses = {"ai_agent": {"name": "AI에이전트", "type": "unemployed", "cohorts": {
            4: {"sheet_id": "A", "sheet_name": "2.2 일자별 신청현황", "header_row": 4}}}}
        r.apply_registry(courses, [], [])
        self.assertEqual(list(courses["ai_agent"]["cohorts"]), [4])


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
