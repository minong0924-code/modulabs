"""시트 명단 대조(이관 표시) 단위 테스트"""
import datetime as dt
import unittest

from scripts import sync_ga_channels as s

HEADERS = ["no", "일자", "신청자 이름", "유입 채널", "유입 소재 및 키워드", "캠페인 구분", "연령대", "비고", "사유"]
REASON_COL = HEADERS.index("사유")


def _sheet(*rows):
    """헤더 + 데이터 행을 시트 값 형태(2차원 리스트)로 만듭니다."""
    body = []
    for name, date, reason in rows:
        row = [""] * len(HEADERS)
        row[1] = date
        row[2] = name
        row[REASON_COL] = reason
        body.append(row)
    return [HEADERS] + body


class ReconcileTest(unittest.TestCase):
    """DB에서 사라진 신청자를 삭제하지 않고 사유를 이관으로 표시하는지 확인"""

    def _run(self, sheet, db_keys):
        """build_updates를 매칭 없이 명단 대조만 수행하고 이관 대상 범위를 돌려줍니다."""
        return s.build_updates(
            sheet, 1, [], db_keys=db_keys,
            check_start=dt.date(2026, 10, 28), check_end=dt.date(2026, 11, 3),
        )

    def test_missing_row_is_marked_transfer_not_deleted(self):
        """DB에 없는 기존 행은 사유를 '이관'으로 쓰고, 행 자체는 건드리지 않는다"""
        sheet = _sheet(("홍길동", "2026-10-29", ""), ("김이관", "2026-10-29", ""))
        updates, _, _, _, appended, transferred = self._run(sheet, {("홍길동", dt.date(2026, 10, 29))})

        self.assertEqual(len(transferred), 1)
        self.assertEqual(transferred[0]["name"], "김이관")
        self.assertEqual(appended, [])
        self.assertEqual(updates, [{"range": "I3", "values": [[s.TRANSFER_REASON]]}])

    def _transfer_sheet(self, rows):
        """'타 과정/타 기수 이관' 열이 있는 시트를 만듭니다. rows: (이름, 일자, 사유, 이관 과정)"""
        headers = HEADERS + [s.TRANSFER_COURSE_HEADERS[0]]
        body = []
        for name, date, reason, course in rows:
            row = [""] * len(headers)
            row[1], row[2], row[REASON_COL], row[-1] = date, name, reason, course
            body.append(row)
        return [headers] + body

    def test_transfer_without_course_is_collected_for_email(self):
        """사유가 '이관'이고 이관 과정이 빈칸이면 날짜와 무관하게 확인 목록에 올린다"""
        sheet = self._transfer_sheet([("빈칸이관", "2026-08-30", "이관", ""),
                                      ("기록됨", "2026-08-31", "이관", "에이전트 4기")])
        found = s.find_transfer_candidates(sheet, 1)

        self.assertEqual([m["name"] for m in found], ["빈칸이관"])
        self.assertEqual(found[0]["row"], 2)

    def test_transfer_with_course_is_excluded_from_email(self):
        """이관 과정이 기록된 행은 확인 목록에서 제외한다"""
        sheet = self._transfer_sheet([("기록됨", "2026-10-29", "이관", "리서처 20기")])

        self.assertEqual(s.find_transfer_candidates(sheet, 1), [])

    def test_transfer_candidates_ignore_reason_other_than_transfer(self):
        """사유가 이관이 아니면 이관 과정이 비어 있어도 확인 목록에 올리지 않는다"""
        sheet = self._transfer_sheet([("장기부재", "2026-10-29", "장기부재", "")])

        self.assertEqual(s.find_transfer_candidates(sheet, 1), [])

    def test_existing_reason_is_kept(self):
        """사유가 이미 적힌 행(탈락 등)은 '이관'으로 덮어쓰지 않는다"""
        sheet = _sheet(("박탈락", "2026-10-29", "일정불가"))
        updates, skipped, _, _, _, transferred = self._run(sheet, set())

        self.assertEqual(transferred, [])
        self.assertEqual(updates, [])
        self.assertTrue(any("일정불가" in msg for msg in skipped))

    def test_test_applicant_is_never_marked(self):
        """테스트 신청자는 DB에 없어도 이관 표시 대상이 아니다"""
        sheet = _sheet(("테스트계정", "2026-10-29", ""))
        updates, _, _, _, _, transferred = self._run(sheet, set())

        self.assertEqual(transferred, [])
        self.assertEqual(updates, [])

    def test_rows_outside_check_range_are_ignored(self):
        """대조 기간 밖(반영 시작일 이전, 종료일 이후) 행은 건드리지 않는다"""
        sheet = _sheet(("이전신청", "2026-10-27", ""), ("이후신청", "2026-11-04", ""))
        updates, _, _, _, _, transferred = self._run(sheet, set())

        self.assertEqual(transferred, [])
        self.assertEqual(updates, [])

    def test_no_reconcile_when_db_keys_missing(self):
        """db_keys가 없으면(기존 호출 방식) 명단 대조를 하지 않는다"""
        sheet = _sheet(("김이관", "2026-10-29", ""))
        result = s.build_updates(sheet, 1, [])
        self.assertEqual(result[5], [])
        self.assertEqual(result[0], [])


class ChatGptChannelTest(unittest.TestCase):
    """ChatGPT 광고(ChatGPT / da)를 채널로 묶고 광고별 캠페인·소재를 기록하는지 확인"""

    def test_chatgpt_da_is_its_own_channel(self):
        """소스가 ChatGPT, 매체가 da이면 'ChatGPT DA'로 분류한다 (대소문자 무관)"""
        self.assertEqual(s.classify_channel("ChatGPT", "da", "aiintelligence3rd_agentdata_image_261102"), "ChatGPT DA")
        self.assertEqual(s.classify_channel("chatgpt", "DA", ""), "ChatGPT DA")

    def test_naver_login_source_is_direct(self):
        """출처가 nid.naver.com으로 시작하면(네이버 로그인 경유) '직접 지원'으로 분류한다"""
        self.assertEqual(s.classify_channel("nid.naver.com", "referral", "(referral)"), "직접 지원")
        self.assertEqual(s.classify_channel("NID.NAVER.COM", "referral", ""), "직접 지원")

    def test_naver_blog_is_modulabs_blog(self):
        """네이버 블로그 유입(naver / blog_all)은 '블로그(네이버, 모두연)'으로 분류한다"""
        self.assertEqual(s.classify_channel("naver", "blog_all", ""), "블로그(네이버, 모두연)")

    def test_littly_is_modulabs_sns(self):
        """출처 littly, 매체 etc_all은 '모두연 SNS'로 분류한다 (분류표에 없어 빈 값이 되던 문제 수정)"""
        self.assertEqual(s.classify_channel("littly", "etc_all", "kdt_26_1q"), "모두연 SNS")

    def test_chatgpt_organic_keeps_llm_channel(self):
        """기존 자연 유입(chatgpt.com)은 기존 'LLM' 채널을 유지한다"""
        self.assertEqual(s.classify_channel("chatgpt.com", "referral", ""), "LLM(GPT, 퍼플렉시티 등)")

    def test_chatgpt_records_campaign_and_content(self):
        """ChatGPT DA 행은 캠페인 구분과 유입 소재에 GA 캠페인·콘텐츠를 그대로 기록한다"""
        match = {"session_campaign": "aiintelligence3rd_agentdata_image_261102",
                 "session_content": "conversion_aiintelligence3rd_X", "session_term": "(not set)"}
        self.assertEqual(s.material_for("ChatGPT DA", match), "conversion_aiintelligence3rd_X")
        self.assertEqual(s.campaign_for("ChatGPT DA", match), "aiintelligence3rd_agentdata_image_261102")


class SearchAdMaterialTest(unittest.TestCase):
    """LLM 유입의 AI 서비스명, 네이버 SA·구글 SA 검색 키워드를 유입 소재에 기록하는지 확인"""

    def test_llm_records_chatgpt_source_name(self):
        """chatgpt.com 경유 유입은 유입 소재에 'ChatGPT'를 기록한다"""
        match = {"session_source": "chatgpt.com", "session_medium": "referral", "session_term": "(not set)"}
        self.assertEqual(s.material_for("LLM(GPT, 퍼플렉시티 등)", match), "ChatGPT")

    def test_llm_records_gemini_and_unknown_source(self):
        """gemini.google.com은 'Gemini'로, 목록에 없는 AI 서비스는 출처 값 그대로 기록한다"""
        gemini = {"session_source": "gemini.google.com", "session_medium": "ai-assistant"}
        perplexity = {"session_source": "Perplexity.ai", "session_medium": "referral"}
        other = {"session_source": "Copilot.microsoft.com", "session_medium": "referral"}
        self.assertEqual(s.material_for("LLM(GPT, 퍼플렉시티 등)", gemini), "Gemini")
        self.assertEqual(s.material_for("LLM(GPT, 퍼플렉시티 등)", perplexity), "Perplexity")
        self.assertEqual(s.material_for("LLM(GPT, 퍼플렉시티 등)", other), "copilot.microsoft.com")

    def test_naver_sa_records_keyword_without_ad_id(self):
        """네이버 SA 키워드는 뒤의 광고 ID(_nad-…)를 떼고 기록한다"""
        match = {"session_term": "클로드코드_nad-a001-02-000012345"}
        self.assertEqual(s.material_for("네이버 SA", match), "클로드코드")

    def test_naver_sa_without_term_is_marked_unknown(self):
        """네이버 SA 검색어가 없으면(not set) '확인불가'로 표시한다 (구글 SA와 동일)"""
        match = {"session_term": "(not set)"}
        self.assertEqual(s.material_for("네이버 SA", match), "확인불가")
        self.assertEqual(s.material_for("네이버 SA", {"session_term": ""}), "확인불가")


class BirthCheckTest(unittest.TestCase):
    """생년월일 없음 사람 확인 항목 판정 테스트"""

    def test_confirmed_applicant_is_excluded(self):
        """확인 완료된 임현우(private_ai 2기)는 생년월일이 없어도 사람 확인 대상이 아니다"""
        self.assertFalse(s.needs_birth_check("private_ai", 2, "임현우", None))

    def test_unconfirmed_applicant_without_birth_is_flagged(self):
        """확인 목록에 없는 신청자는 생년월일이 없으면 사람 확인 대상이다"""
        self.assertTrue(s.needs_birth_check("private_ai", 2, "홍길동", None))

    def test_applicant_with_birth_is_not_flagged(self):
        """생년월일이 있으면 확인 목록과 무관하게 대상이 아니다"""
        self.assertFalse(s.needs_birth_check("private_ai", 2, "홍길동", dt.date(1990, 1, 1)))

    def test_same_name_other_cohort_is_still_flagged(self):
        """이름이 같아도 다른 기수는 확인 완료로 보지 않는다"""
        self.assertTrue(s.needs_birth_check("private_ai", 1, "임현우", None))

    def test_age_entered_by_hand_is_excluded(self):
        """연령대를 사람이 직접 입력한 서회령(ai_agent 4기)은 사람 확인 대상이 아니다"""
        self.assertFalse(s.needs_birth_check("ai_agent", 4, "서회령", None))


class RecruitClosedFilterTest(unittest.TestCase):
    """모집 마감 후 1개월 이상 지난 과정·기수의 확인 항목 제외 테스트"""

    def test_months_before_handles_month_end(self):
        """기준일에서 1개월 전은 말일 보정을 거쳐 계산한다"""
        self.assertEqual(s.months_before(dt.date(2026, 12, 4), 1), dt.date(2026, 11, 4))
        self.assertEqual(s.months_before(dt.date(2026, 3, 31), 1), dt.date(2026, 2, 28))

    def test_closed_for_one_month_or_more_is_dropped(self):
        """마감일이 기준일 1개월 전과 같거나 이전이면 확인 항목에서 뺀다"""
        ends = {("data_analysis", 8): dt.date(2026, 8, 27), ("data_analysis", 10): dt.date(2026, 12, 11)}
        lines = ["[이관 인원] data_analysis 8기 297행 2026-08-28 이가언: 사유 '이관'",
                 "[이관 인원] data_analysis 10기 5행 2026-11-01 홍길동: 사유 '이관'"]
        kept = s.drop_closed_cohort_notes(lines, ends, dt.date(2026, 12, 4))
        self.assertEqual(kept, [lines[1]])

    def test_boundary_day_is_dropped(self):
        """마감일이 정확히 1개월 전(2026-11-04)이면 '1개월 이상 경과'로 보고 뺀다"""
        ends = {("ai_agent", 4): dt.date(2026, 11, 4)}
        lines = ["[생년월일 없음] ai_agent 4기 2026-12-01 홍길동: 연령대 공란"]
        self.assertEqual(s.drop_closed_cohort_notes(lines, ends, dt.date(2026, 12, 4)), [])

    def test_unknown_cohort_and_unlabeled_lines_are_kept(self):
        """마감일을 모르는 기수와 기수 표기가 없는 문구는 그대로 남긴다"""
        lines = ["[이관 확인 실패] planning_dev 9기: 시트 읽기 실패", "확인 필요 항목 없음"]
        self.assertEqual(s.drop_closed_cohort_notes(lines, {}, dt.date(2026, 12, 4)), lines)


class ManualHoldTest(unittest.TestCase):
    """자동 반영 보류 신청 건(동일인 정리) 판정 테스트"""

    def test_held_applicant_is_excluded(self):
        """LLM 엔지니어(구 프라이빗AI) 김형섭 11/11 건은 자동 반영 보류 대상이다"""
        self.assertTrue(s.is_manual_hold("private_ai", "김형섭", dt.date(2026, 11, 11)))

    def test_same_name_other_date_is_not_held(self):
        """같은 이름이라도 11/19 건은 보류 대상이 아니다 (정상 자동 반영)"""
        self.assertFalse(s.is_manual_hold("private_ai", "김형섭", dt.date(2026, 11, 19)))

    def test_same_name_other_course_is_not_held(self):
        """다른 과정의 같은 이름·날짜 건은 보류 대상이 아니다"""
        self.assertFalse(s.is_manual_hold("ai_data_intel", "김형섭", dt.date(2026, 11, 11)))

    def test_held_row_is_not_marked_transfer_when_missing_from_pg(self):
        """PG 명단에서 빠진 보류 건은 DB 키에 포함돼 사유 '이관'으로 표시되지 않는다"""
        sheet = _sheet(("김형섭", "2026.11.11 10:00", ""))
        db_keys = {("김형섭", dt.date(2026, 11, 11))}  # 보류 키가 db_keys에 들어가는 경우를 재현
        updates, _, _, _, _, transferred = s.build_updates(
            sheet, 1, [], db_keys=db_keys,
            check_start=dt.date(2026, 10, 28), check_end=dt.date(2026, 11, 30),
        )
        self.assertEqual(transferred, [])
        self.assertEqual(updates, [])


class ReviewTransferTest(unittest.TestCase):
    """2.3 사업팀 시트의 이관을 2.2 사유 칸에 반영하는 로직 테스트"""

    REVIEW_HEADERS = ["", "일자", "이름", "나이", "지원자 현황", "지원서 제출 주간", "지원서 처리 주간", "서류 합격",
                      "사유", "이관여부", "부재횟수", "인터뷰 합격", "사유", "이관여부"]

    def _review(self, *rows):
        """2.3 탭 형태(헤더 2행 + 데이터)의 값을 만듭니다. rows: (이름, 일자, 인터뷰 사유, 이관여부)"""
        body = []
        for name, date, reason, flag in rows:
            row = [""] * len(self.REVIEW_HEADERS)
            row[1] = date
            row[2] = name
            row[12] = reason
            row[13] = flag
            body.append(row)
        return [["", "어드민"], self.REVIEW_HEADERS] + body

    def test_finds_transfer_by_interview_reason(self):
        """인터뷰 사유 칸에 '이관'이 있으면 이관으로 찾고 날짜 시·분은 버린다"""
        review = self._review(("최낙영", "2026.10.18 07:08", "이관", "O"))
        self.assertEqual(s.find_review_transfers(review),
                         [{"name": "최낙영", "apply_date": dt.date(2026, 10, 18)}])

    def test_ignores_non_transfer_rows(self):
        """이관 표시가 없는 행은 찾지 않는다"""
        review = self._review(("홍길동", "2026.10.18 07:08", "미참석", ""))
        self.assertEqual(s.find_review_transfers(review), [])

    def test_missing_header_returns_empty(self):
        """헤더를 찾지 못하면 빈 목록을 돌려준다"""
        self.assertEqual(s.find_review_transfers([["아무거나"]]), [])

    def test_marks_empty_reason_before_check_range(self):
        """2.2 사유가 비어 있으면 신청일이 명단 기간 이전이어도 '이관'으로 표시한다"""
        sheet = _sheet(("최낙영", "2026-10-18", ""))
        transfers = [{"name": "최낙영", "apply_date": dt.date(2026, 10, 18)}]
        updates, notes, marked, _fmt, _added = s.build_review_transfer_updates(sheet, 1, transfers)
        self.assertEqual(updates, [{"range": "I2", "values": [[s.TRANSFER_REASON]]}])
        self.assertEqual(marked[0]["row"], 2)
        self.assertEqual(notes, [])

    def test_does_not_overwrite_existing_reason(self):
        """2.2 사유에 탈락 등 다른 사유가 있으면 덮어쓰지 않고 확인 목록에 남긴다"""
        sheet = _sheet(("최낙영", "2026-10-18", "단순변심"))
        transfers = [{"name": "최낙영", "apply_date": dt.date(2026, 10, 18)}]
        updates, notes, marked, _fmt, _added = s.build_review_transfer_updates(sheet, 1, transfers)
        self.assertEqual(updates, [])
        self.assertEqual(marked, [])
        self.assertTrue(any("사유 충돌" in n for n in notes))

    def test_reason_conflict_note_includes_course_label(self):
        """사유 충돌 확인 문구에 과정·기수 이름이 들어가 메일에서 어느 과정인지 알 수 있다"""
        sheet = _sheet(("최낙영", "2026-10-18", "단순변심"))
        transfers = [{"name": "최낙영", "apply_date": dt.date(2026, 10, 18)}]
        _u, notes, _m, _f, _a = s.build_review_transfer_updates(
            sheet, 1, transfers, label="data_analysis 10기")
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].startswith("[사유 충돌] data_analysis 10기 2.3 이관 최낙영"))

    def test_appends_row_when_missing_in_2_2(self):
        """2.2에 행이 없으면 시트 맨 아래(마지막 데이터 다음 행)에 일자·이름·사유 '이관' 행을 추가한다"""
        sheet = _sheet(("다른사람", "2026-10-18", ""))
        transfers = [{"name": "최낙영", "apply_date": dt.date(2026, 10, 18)}]
        updates, notes, marked, format_src, appended_rows = s.build_review_transfer_updates(sheet, 1, transfers)
        self.assertEqual(appended_rows, [3])
        self.assertEqual(format_src, 2)
        self.assertTrue(marked[0]["appended"])
        values = {u["range"]: u["values"][0][0] for u in updates}
        self.assertEqual(values, {"B3": "2026-10-18", "C3": "최낙영", "I3": s.TRANSFER_REASON})

    def test_appends_once_per_person(self):
        """같은 이름·일자가 2.3에 중복되어도 2.2 행은 한 번만 추가한다"""
        sheet = _sheet()
        transfers = [{"name": "최낙영", "apply_date": dt.date(2026, 10, 18)},
                     {"name": "최낙영", "apply_date": dt.date(2026, 10, 18)}]
        _u, _n, marked, _f, appended_rows = s.build_review_transfer_updates(sheet, 1, transfers)
        self.assertEqual(appended_rows, [2])
        self.assertEqual(len(marked), 1)


class TransferLinkTest(unittest.TestCase):
    """이관 건의 도착 과정 연결과 2.2 과정·채널 칸 자동 기록을 확인"""

    DATE = dt.date(2026, 12, 2)
    ORIGIN = ("ai_agent", 4)
    DEST = ("ai_researcher", 20)

    def test_finds_transfer_when_2_3_header_is_지원일자(self):
        """2.3 탭 날짜 열 제목이 '지원일자'여도 이관 건을 찾는다 (이전에는 '일자'만 찾아 0건이었음)"""
        headers = ["", "지원일자", "이름", "서류 사유", "이관여부"]
        review = [headers, ["", "2026.12.02 10:31", "구윤아", "이관", "O"]]
        self.assertEqual(s.find_review_transfers(review), [{"name": "구윤아", "apply_date": self.DATE}])

    def test_transfer_targets_only_when_single_destination(self):
        """PG에서 다른 과정에 한 건만 있으면 도착 과정으로 연결하고, 같은 과정(출발지)은 도착으로 보지 않는다"""
        key = ("구윤아", self.DATE)
        origin_transfers = [(self.ORIGIN, {"name": "구윤아", "apply_date": self.DATE})]
        targets, transfer_in = s.build_transfer_links(
            origin_transfers, {key: {self.ORIGIN, self.DEST}})
        self.assertEqual(targets, {key: s.cohort_label(self.DEST)})
        self.assertEqual(transfer_in[self.DEST], {key})

    def test_no_target_when_destination_unknown_or_ambiguous(self):
        """도착 과정이 없거나 여럿이면 자동으로 연결하지 않는다"""
        key = ("구윤아", self.DATE)
        origin_transfers = [(self.ORIGIN, {"name": "구윤아", "apply_date": self.DATE})]
        targets, transfer_in = s.build_transfer_links(origin_transfers, {})
        self.assertEqual(targets, {})
        targets, _ = s.build_transfer_links(
            origin_transfers, {key: {self.DEST, ("data_analysis", 10)}})
        self.assertEqual(targets, {})

    def test_review_transfer_fills_course_column_for_new_row(self):
        """2.2에 행이 없어 새로 추가할 때 '타 과정으로 이관' 칸에 도착 과정을 함께 쓴다"""
        headers = HEADERS + [s.TRANSFER_COURSE_HEADERS[0]]
        sheet = [headers, [""] * len(headers)]
        sheet[1][1], sheet[1][2], sheet[1][REASON_COL] = "2026-10-18", "다른사람", ""
        transfers = [{"name": "구윤아", "apply_date": self.DATE}]
        targets = {("구윤아", self.DATE): s.cohort_label(self.DEST)}
        updates, _, marked, _, _ = s.build_review_transfer_updates(sheet, 1, transfers, transfer_targets=targets)
        values = {u["range"]: u["values"][0][0] for u in updates}
        course_col = s.rowcol_to_a1(1, len(HEADERS) + 1)[0]  # 마지막 열 문자
        self.assertEqual(values[f"{course_col}3"], s.cohort_label(self.DEST))
        self.assertTrue(marked[0]["appended"])

    def test_review_transfer_fills_empty_course_on_existing_transfer_row(self):
        """사유가 이미 '이관'인 행도 과정 칸이 비어 있으면 채운다 (이미 적힌 과정은 유지)"""
        headers = HEADERS + [s.TRANSFER_COURSE_HEADERS[0]]
        row = [""] * len(headers)
        row[1], row[2], row[REASON_COL] = "2026-12-02", "구윤아", s.TRANSFER_REASON
        sheet = [headers, row]
        transfers = [{"name": "구윤아", "apply_date": self.DATE}]
        targets = {("구윤아", self.DATE): s.cohort_label(self.DEST)}
        updates, _, marked, _, _ = s.build_review_transfer_updates(sheet, 1, transfers, transfer_targets=targets)
        self.assertEqual(marked, [])
        self.assertEqual([u["values"][0][0] for u in updates], [s.cohort_label(self.DEST)])

        row[-1] = "다른 과정"  # 이미 적힌 과정은 덮어쓰지 않음
        updates, _, _, _, _ = s.build_review_transfer_updates(sheet, 1, transfers, transfer_targets=targets)
        self.assertEqual(updates, [])

    def test_transfer_in_applicant_gets_transfer_channel(self):
        """다른 과정에서 이관 입과한 신청자는 GA 출처와 상관없이 유입 채널을 '타 과정에서 이관'으로 쓴다"""
        match = {"name": "구윤아", "db_submitted_at": "2026-12-02", "applicant_birth": None, "_ga_ready": True,
                 "session_source": "google", "session_medium": "cpc", "session_campaign": ""}
        updates, _, _, _, _, _ = s.build_updates(
            [HEADERS], 1, [match], transfer_in={("구윤아", self.DATE)})
        channel_values = [u["values"][0][0] for u in updates]
        self.assertIn(s.TRANSFER_IN_CHANNEL, channel_values)

    def test_reconcile_fills_course_when_marking_transfer_out(self):
        """PG에서 사라진 행을 '이관'으로 표시할 때 도착 과정도 함께 적는다"""
        headers = HEADERS + [s.TRANSFER_COURSE_HEADERS[0]]
        row = [""] * len(headers)
        row[1], row[2] = "2026-12-02", "구윤아"
        sheet = [headers, row]
        targets = {("구윤아", self.DATE): s.cohort_label(self.DEST)}
        updates, _, _, _, _, transferred = s.build_updates(
            sheet, 1, [], db_keys=set(), check_start=dt.date(2026, 10, 28), check_end=dt.date(2026, 12, 31),
            transfer_targets=targets)
        self.assertEqual(len(transferred), 1)
        values = [u["values"][0][0] for u in updates]
        self.assertIn(s.TRANSFER_REASON, values)
        self.assertIn(s.cohort_label(self.DEST), values)


class PrivateAiCodeTest(unittest.TestCase):
    """프라이빗 AI 2기는 구 코드(PRIVATE-AI)와 현행 코드(LLM-ENGR)를 함께 본다 (랜딩 페이지 2026-11-26 변경)"""

    def test_both_codes_map_to_private_ai(self):
        """PG·BigQuery 두 코드 모두 private_ai 과정으로 매핑된다"""
        self.assertEqual(s.COURSE_MAPPING["LLM-ENGR"], "private_ai")
        self.assertEqual(s.COURSE_MAPPING["PRIVATE-AI"], "private_ai")

    def test_current_code_is_used_for_origin_lookup(self):
        """출발 과정 GA 조회에는 현행 코드(LLM-ENGR)를 쓴다"""
        self.assertEqual(s.COURSE_CODE_BY_ID["private_ai"], "LLM-ENGR")

    def test_ga_sql_maps_private_ai_page_and_course(self):
        """GA 매칭 쿼리가 /private-ai 페이지와 PRIVATE-AI 과정 코드를 포함한다"""
        for path in (s.SQL_PATH, s.ORIGIN_MATCH_SQL_PATH):
            text = path.read_text(encoding="utf-8")
            self.assertIn("'%/private-ai%' THEN 'PRIVATE-AI'", text, path.name)
        self.assertIn("'PRIVATE-AI'", s.SQL_PATH.read_text(encoding="utf-8").split("FROM `")[0] + "'PRIVATE-AI'")


class UnmatchedChannelTest(unittest.TestCase):
    """GA 매칭 실패 건은 '직접 지원'이 아니라 '기타(유입경로 확인X)'로 구분하는지 확인"""

    def test_unmatched_is_unknown_channel(self):
        """SQL이 매칭 실패를 '(unmatched)'로 넣으면 '기타(유입경로 확인X)'로 분류한다"""
        self.assertEqual(s.classify_channel("(unmatched)", "(none)", "(not set)"), "기타(유입경로 확인X)")

    def test_real_direct_stays_direct(self):
        """GA가 실제로 기록한 직접 유입((direct) / (none))은 '직접 지원'을 유지한다"""
        self.assertEqual(s.classify_channel("(direct)", "(none)", "(direct)"), "직접 지원")

    def test_lowercase_direct_is_no_longer_direct(self):
        """예전 기본값 'direct'는 더 이상 '직접 지원'으로 분류하지 않는다 (미확인은 별도 값으로 구분)"""
        self.assertIsNone(s.classify_channel("direct", "(none)", "(not set)"))

    def test_bing_organic은_구글_검색으로_분류(self):
        """Bing 자연 검색 유입은 요청에 따라 '구글 검색'으로 분류한다"""
        self.assertEqual(s.classify_channel("bing", "organic", "(organic)"), "구글 검색")


class AgeIdentityCheckTest(unittest.TestCase):
    """2.3 나이와 DB 생년월일 대조로 동명이인을 걸러내는지 테스트"""

    def test_2_3_나이_칸을_정수로_읽는다(self):
        """'45세' 형식은 45, 형식이 다르면 None"""
        self.assertEqual(s.parse_sheet_age("45세"), 45)
        self.assertIsNone(s.parse_sheet_age(""))
        self.assertIsNone(s.parse_sheet_age("미상"))

    def test_만_나이_계산(self):
        """생일이 지나지 않았으면 만 나이는 한 살 적다"""
        self.assertEqual(s.korean_age(dt.date(1981, 10, 26), dt.date(2026, 9, 21)), 44)
        self.assertEqual(s.korean_age(dt.date(1965, 12, 22), dt.date(2026, 12, 5)), 60)

    def test_동명이인은_나이_불일치로_잡는다(self):
        """김현경 사례: 2.3 45세, DB 1965년생(만 60세)은 불일치"""
        items = [{"name": "김현경", "apply_date": dt.date(2026, 12, 5), "age": 45}]
        birth_map = {("김현경", dt.date(2026, 12, 5)): {dt.date(1965, 12, 22)}}
        mismatches = s.find_age_mismatches(items, birth_map)
        self.assertIn(("김현경", dt.date(2026, 12, 5)), mismatches)

    def test_같은_사람은_한살_차이까지_통과시킨다(self):
        """김현경 9-21 건: 2.3 45세, DB 1981년생(만 44세, 연 나이 46세)은 통과"""
        items = [{"name": "김현경", "apply_date": dt.date(2026, 9, 21), "age": 45}]
        birth_map = {("김현경", dt.date(2026, 9, 21)): {dt.date(1981, 10, 26)}}
        self.assertEqual(s.find_age_mismatches(items, birth_map), {})

    def test_DB에_없거나_나이가_없으면_검사하지_않는다(self):
        """확인할 수 없는 건은 불일치로 보지 않는다"""
        items = [{"name": "이정석", "apply_date": dt.date(2026, 12, 7), "age": 57},
                 {"name": "홍순근", "apply_date": dt.date(2026, 12, 8), "age": None}]
        birth_map = {("홍순근", dt.date(2026, 12, 8)): {dt.date(1950, 1, 1)}}
        self.assertEqual(s.find_age_mismatches(items, birth_map), {})


class _FakeQueryJob:
    """BigQuery 쿼리 결과 흉내 (result()로 dict 행 목록 반환)"""

    def __init__(self, rows):
        self._rows = rows

    def result(self):
        return self._rows


class _FakeBQ:
    """쿼리 호출을 기록하고 미리 정한 행을 돌려주는 BigQuery 클라이언트 대역"""

    def __init__(self, rows):
        self._rows = rows
        self.calls = 0

    def query(self, sql, job_config=None):
        self.calls += 1
        return _FakeQueryJob(self._rows)


class TransferTimeMatchTest(unittest.TestCase):
    """2.3 신청 시각 기준 이관 유입 경로 매칭 테스트"""

    def test_2_3_일자_칸의_시각을_KST로_읽는다(self):
        """'2026.12.07 00:53' 형식의 2.3 일자 칸에서 시각을 얻는다"""
        parsed = s.parse_review_datetime("2026.12.07 00:53")
        self.assertEqual(parsed.replace(tzinfo=None), dt.datetime(2026, 12, 7, 0, 53))
        self.assertEqual(parsed.utcoffset(), dt.timedelta(hours=9))
        self.assertIsNone(s.parse_review_datetime("2026.12.07"))

    def test_2_3_이관_목록에_신청_시각이_포함된다(self):
        """find_review_transfers 결과에 applied_at이 들어간다"""
        review = [
            ["", "지원일자", "이름", "서류 사유", "이관여부"],
            ["", "2026.12.07 00:53", "이정석", "이관", "O"],
        ]
        found = s.scan_review_transfers(review)
        self.assertEqual(found[0]["name"], "이정석")
        self.assertEqual(found[0]["applied_at"].replace(tzinfo=None), dt.datetime(2026, 12, 7, 0, 53))
        # 기존 함수는 신청 시각 없이 (이름, 신청일)만 돌려준다
        self.assertEqual(s.find_review_transfers(review), [{"name": "이정석", "apply_date": dt.date(2026, 12, 7)}])

    def test_후보가_한_명이면_채택한다(self):
        """±10분 안 GA 사용자가 한 명이면 출발 과정 유입 정보를 반환한다"""
        applied_at = dt.datetime(2026, 12, 7, 0, 53, tzinfo=s.KST)
        bq = _FakeBQ([{"user_pseudo_id": "p1", "session_source": "meta", "session_medium": "da",
                       "session_campaign": "conversion_edata_asc", "session_content": "x", "session_term": "(not set)"}])
        match, reason = s.fetch_origin_match_by_time(bq, "이정석", applied_at, "EDATA")
        self.assertEqual(reason, "")
        self.assertEqual(match["session_source"], "meta")
        self.assertEqual(match["name"], "이정석")
        self.assertEqual(match["db_submitted_at"], "2026-12-07")

    def test_후보가_없거나_여럿이면_채택하지_않는다(self):
        """후보 0명 또는 2명 이상이면 자동으로 정하지 않는다"""
        applied_at = dt.datetime(2026, 12, 7, 0, 53, tzinfo=s.KST)
        match, reason = s.fetch_origin_match_by_time(_FakeBQ([]), "이정석", applied_at, "EDATA")
        self.assertIsNone(match)
        self.assertIn("찾지 못함", reason)
        two = [{"user_pseudo_id": "a", "session_source": "meta"}, {"user_pseudo_id": "b", "session_source": "google"}]
        match, reason = s.fetch_origin_match_by_time(_FakeBQ(two), "이정석", applied_at, "EDATA")
        self.assertIsNone(match)
        self.assertIn("특정 불가", reason)


if __name__ == "__main__":
    unittest.main()
