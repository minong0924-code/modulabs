"""BigQuery 매칭 결과를 과정별 구글 시트 '2.2 일자별 신청현황'에 반영하는 스크립트.

흐름:
  1. sql/ga_applicant_match.sql을 날짜별로 실행해 내부 지원자 DB와 GA 유입 정보를 매칭
     (uuid 우선, 없으면 신청 시각 ±10분. 매칭 실패는 '기타(유입경로 확인X)')
  2. 과정/기수별 시트를 읽어 같은 날짜·같은 이름의 행을 찾음
  3. 비어 있는 유입 채널/소재/캠페인 칸만 채움 (사람이 입력한 값은 덮어쓰지 않음)
  4. 명단 대조(PG 기준): PG에 새로 생긴 신청자(다른 과정 이관 입과 등)는 행을 추가하고, 시트에 있지만 PG에서 사라진
     신청자는 행을 지우지 않고 사유 칸에 '이관'을 적음 (사유가 이미 있으면 그대로 둠)
     기본 기간은 반영 시작일(2026-10-28)부터 어제까지 전체입니다.
     BigQuery는 GA 유입 정보 보강에만 쓰며, 사람이 확인할 항목은 logs/manual_check.txt에 기록합니다.

기본값은 드라이런(시트 변경 없음)입니다. --apply 를 붙여야 실제로 기록합니다.
"""

import argparse
import calendar
import datetime as dt
import json
import logging
import os
import re
import sys
import time
import tomllib
from collections import defaultdict
from pathlib import Path

import gspread
import psycopg
from google.api_core.exceptions import NotFound
from google.cloud import bigquery
from google.oauth2.service_account import Credentials
from gspread.utils import rowcol_to_a1

# src 패키지 import를 위해 프로젝트 루트를 경로에 추가
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SECRETS_PATH = PROJECT_ROOT / ".streamlit" / "secrets.toml"
sys.path.insert(0, str(PROJECT_ROOT))
# 같은 폴더의 DB 추출 모듈(sync_applicants_from_db)을 import하기 위해 scripts 폴더도 경로에 추가
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from src import registry  # noqa: E402
from src.config import COHORT_SETTINGS, COURSE_MAPPING, COURSES, RECRUITING_COHORTS  # noqa: E402
from sync_applicants_from_db import EXTRACT_SQL_ALL, ENV_PATH, load_env  # noqa: E402

# PG 기준 명단 조회: DB 추출 조건과 같되, 생년월일이 없는 신청자도 포함 (연령대만 비움)
PG_APPLICANT_SQL = EXTRACT_SQL_ALL.replace("  AND p.birth IS NOT NULL\n", "")
assert PG_APPLICANT_SQL != EXTRACT_SQL_ALL, "PG 추출 SQL에서 생년월일 조건을 찾지 못했습니다."
# 휴대폰 번호로 테스트 여부를 판단하려고 전화번호 열을 추가 (이름이 달라도 같은 번호면 테스트)
PG_APPLICANT_SQL = PG_APPLICANT_SQL.replace("    p.name,\n", "    p.name,\n    p.phone_number,\n", 1)
assert "p.phone_number" in PG_APPLICANT_SQL, "PG 추출 SQL에 전화번호 열을 추가하지 못했습니다."

# 테스트 계정이 쓰는 휴대폰 번호 (숫자만). 이 번호로 들어온 신청은 이름과 무관하게 기록에서 제외
TEST_PHONE_NUMBERS = {"01077593244"}

# 매일 사람이 확인해야 할 항목을 적는 파일 (메일 알림에 포함)
HUMAN_CHECK_PATH = PROJECT_ROOT / "logs" / "manual_check.txt"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("sync_ga_channels")

SQL_PATH = PROJECT_ROOT / "sql" / "ga_applicant_match.sql"
# 이관 나간 과정의 GA 유입 정보를 찾는 쿼리 (이관 누락 인원 유입 경로 보정용)
ORIGIN_MATCH_SQL_PATH = PROJECT_ROOT / "sql" / "ga_transfer_origin_match.sql"
# 내부 DB에 신청 기록이 없는 2.3 이관 건을 신청 시각(±10분)으로 찾는 쿼리
ORIGIN_TIME_MATCH_SQL_PATH = PROJECT_ROOT / "sql" / "ga_transfer_origin_by_time.sql"
BQ_PROJECT = "modulabs-ga-workspace"
# 2.1 일자별 유입현황을 적재한 테이블 (과정·기수별 마지막 일자 = 모집 마감일 기본값)
DAILY_INFLOW_TABLE_ID = f"{BQ_PROJECT}.Modulabs_internal_DB.dash_daily_inflow"
KST = dt.timezone(dt.timedelta(hours=9))

BQ_SCOPES = ["https://www.googleapis.com/auth/bigquery"]
# 시트 쓰기를 위해 읽기/쓰기 스코프 사용 (src/sheets_client.py의 읽기 전용 스코프와 별개)
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# 시트에서 사용하는 컬럼명 (config.COLUMN_MAPPING 값과 동일)
TARGET_HEADERS = {
    "date": "일자",
    "name": "신청자 이름",
    "channel": "유입 채널",
    "material": "유입 소재 및 키워드",
    "campaign": "캠페인 구분",
    "age": "연령대",
    "note": "비고",
    "reason": "사유",
}

# 헤더 행 자동 탐지 시 반드시 있어야 하는 컬럼
REQUIRED_HEADER_TITLES = ("일자", "신청자 이름")

# 시트에 없을 수 있어서 없으면 건너뛰는 컬럼
OPTIONAL_FIELDS = {"campaign", "age", "note", "reason"}

# DB 명단에서 사라진 신청자(다른 과정으로 이관 등)의 사유 칸에 적는 값. 행은 삭제하지 않습니다.
TRANSFER_REASON = "이관"

# 2.2 신청현황 시트의 이관 과정 열 제목 후보 (이관 인원 확인 목록 판단에 사용, 시트마다 표기가 다를 수 있어 여러 개 허용)
TRANSFER_COURSE_HEADERS = ("타 과정으로 이관", "타 과정/타 기수 이관")

# 2.3 사업팀 시트의 날짜 열 제목 후보 (시트마다 '일자' 또는 '지원일자'로 적혀 있음)
REVIEW_DATE_HEADERS = ("일자", "지원일자")

# 다른 과정에서 이관 입과한 신청자의 2.2 유입 채널 값 (config.CHANNEL_GROUP_MAP에서 '이관' 그룹으로 집계)
TRANSFER_IN_CHANNEL = "타 과정에서 이관"

# 이 날짜 이전 신청자는 기록하지 않음 (기존 시트 데이터 보호, 신규 신청분부터 반영)
APPLY_START_DATE = dt.date(2026, 10, 28)

# 오늘 미리 기록한 신청자 중, GA 데이터가 갱신되는 다음 날 다시 확인해서 덮어써야 하는 대상
# 키: 신청일(YYYY-MM-DD), 값: 신청자 이름 집합
REFRESH_APPLICANTS = {
    "2026-10-29": {"박재성", "임리원", "장재선", "이경수", "박은주", "이조원"},
}
# 다시 확인 대상의 덮어쓰기 가능 필드 (연령대는 생년월일 기준이라 제외)
REFRESHABLE_FIELDS = {"channel", "material", "campaign"}

# 사람이 확인을 끝낸 '생년월일 없음' 신청자. PG에 생년월일이 없는 것이 확인된 경우 사람 확인 항목에서 제외합니다.
# 연령대를 사람이 2.2 시트에 직접 입력한 경우도 포함합니다 (입력된 시트 값은 자동 반영이 덮어쓰지 않음).
# 키: (과정 id, 기수, 이름).
BIRTH_CONFIRMED_MISSING = {
    ("private_ai", 2, "임현우"),
    ("ai_agent", 4, "서회령"),
}

# 모집 마감 후 이 개월 수 이상 지난 과정·기수는 사람 확인 목록(메일)에서 제외합니다
RECRUIT_CLOSED_MONTHS = 1
# 확인 목록 문구 앞의 '[구분] 과정 N기' 부분을 읽는 패턴
HUMAN_CHECK_LABEL_PATTERN = re.compile(r"^\[[^\]]+\] (\w+) (\d+)기")

# 자동 반영을 막을 신청 건 (동일인 정리 등 사람이 직접 관리). 키: (과정 id, 이름, 신청일)
# 해당 건은 2.2 시트에 값을 쓰지 않고, 명단 대조로 사유 '이관'을 적지 않으며, 2.3 이관도 반영하지 않습니다.
# 기수 구분 없이 과정 전체에 적용합니다 (1기·2기 시트 모두 대상).
# LLM 엔지니어(구 프라이빗AI) 김형섭 11/11 건은 11/19 신청과 동일인이라 자동 반영에서 제외합니다.
MANUAL_HOLD_APPLICANTS = {
    ("private_ai", "김형섭", dt.date(2026, 11, 11)),
}

# 기본 정보는 GA와 무관하게 기록, 유입 정보는 GA 데이터가 준비된 날짜만 기록
BASE_FIELDS = {"date", "name", "age"}
GA_FIELDS = {"channel", "material", "campaign", "note"}

# 자동으로 기록한 유입 정보 내역 (다음 실행에서 자동 입력값인지 판단하는 데 사용)
LOG_TABLE_ID = f"{BQ_PROJECT}.Modulabs_internal_DB.sheet_auto_log"
GA_EVENTS_DATASET = f"{BQ_PROJECT}.analytics_373566527"

# 기록에서 제외할 신청자 이름 (대행사 테스트 데이터)
EXCLUDED_NAMES = {"김보현", "고유진", "진문익"}

# 재직자 과정은 캠페인 구분을 기록하지 않음
EMPLOYED_SKIP_FIELDS = {"campaign", "age"}

# GA (source, medium) → 시트 유입 채널 (기존 시트 입력값과 대조해 학습한 결과)
# medium이 None이면 해당 source의 모든 medium에 적용
CHANNEL_BY_SOURCE_MEDIUM = {
    ("meta", "da"): "메타",
    ("kakao", "cpc"): "카카오 DA",
    ("naver", "bsa_pc"): "네이버 브검",
    ("naver", "bsa_mo"): "네이버 브검",
    ("naver", "cpc"): "네이버 SA",
    ("google", "organic"): "구글 검색",
    # Bing 자연 검색 유입도 요청에 따라 '구글 검색'으로 묶음 (검색엔진 자연 유입 그룹)
    ("bing", "organic"): "구글 검색",
    ("naver", "organic"): "네이버 검색",
    ("m.search.naver.com", "referral"): "네이버 검색",
    ("(direct)", "(none)"): "직접 지원",
    ("kauth.kakao.com", "referral"): "직접 지원",
    ("apply.aiffel.io", "referral"): "직접 지원",
    ("member.modulabs.co.kr", "referral"): "직접 지원",
    ("modulabs.co.kr", "referral"): "직접 지원",
    ("community", "board_all"): "커뮤니티/버티컬",
    # 재직자 과정은 build_updates에서 '모두연 홈페이지'로 바꿈
    ("modulabs", "board_all"): "모두연 배너",
    ("chatgpt.com", None): "LLM(GPT, 퍼플렉시티 등)",
    ("kakao", "list_plus_friends"): "카카오 플러스친구",
    ("kakao", "mail_plus_friends"): "카카오 플러스친구",
    ("kakao", "message_plus_friends"): "카카오 플러스친구",
    ("stibee", None): "모두/광고레터",
    ("solapi", None): "마수동 문자",
    ("youtube", "shorts_all"): "기타(유가)",
    ("youtube", "video_all"): "기타(유가)",
    ("instagram", "shorts_all"): "기타(유가)",
    ("instagram", "board_all"): "기타(유가)",
    # 모두연 네이버 블로그 유입은 자사·커뮤니티로 집계 (config.CHANNEL_GROUP_MAP에서 그룹 지정)
    ("naver", "blog_all"): "블로그(네이버, 모두연)",
    # 재직자 과정 모두연 블로그 유입 (GA 출처 modulabs, 매체 blog_all, 소재에 modulabsblog 포함)
    ("modulabs", "blog_all"): "블로그(네이버, 모두연)",
    # Gemini 등 AI 어시스턴트 경유 유입은 LLM 채널로 집계
    ("gemini.google.com", "ai-assistant"): "LLM(GPT, 퍼플렉시티 등)",
    # 모두연 SNS 유입 (GA 출처 littly, 매체 etc_all)
    ("littly", "etc_all"): "모두연 SNS",
    ("etc", "board_all"): "HRD Net",
    ("goyong24", "referral"): "HRD Net",
    ("work24.go.kr", "referral"): "HRD Net",
}

# GA 매칭 실패(또는 출처 확인 불가) 시 SQL이 넣는 session_source 값과 그때 쓰는 시트 채널 이름
UNMATCHED_SOURCE = "(unmatched)"
UNKNOWN_CHANNEL = "기타(유입경로 확인X)"

# 출처가 이 문자열로 시작하면 '직접 지원'으로 분류 (네이버 로그인 페이지 경유 신청, 예: nid.naver.com)
NAVER_LOGIN_SOURCE_PREFIX = "nid.naver.com"

# 구글 SA로 분류하는 캠페인명 패턴 (_sa 토큰, B2B 교육, 리서처 abroad·exact 키워드 캠페인)
GOOGLE_SA_RE = re.compile(r"(^|_)sa($|_)|b2b_education|abroad|exact", re.IGNORECASE)

# 시트의 '일자' 셀 형식 후보 (실제 형식과 다르면 여기에 추가)
DATE_FORMATS = [
    "%Y-%m-%d",
    "%Y.%m.%d",
    "%Y/%m/%d",
    "%Y. %m. %d.",
    "%Y-%m-%d %H:%M:%S",
]

# GA에서 값이 없을 때 쓰는 placeholder (시트에 기록하지 않음)
GA_PLACEHOLDERS = {"(not set)", "(not provided)"}

# LLM 채널 유입의 출처(GA session_source)를 시트에 보기 좋은 이름으로 바꿉니다. 목록에 없으면 출처 값을 그대로 씁니다.
LLM_SOURCE_NAMES = {
    "chatgpt.com": "ChatGPT",
    "gemini.google.com": "Gemini",
    "perplexity.ai": "Perplexity",
    "www.perplexity.ai": "Perplexity",
    "claude.ai": "Claude",
}

# GA가 유입 원본이 없을 때 캠페인에 붙이는 기본값 (캠페인 구분에 기록하지 않음)
GA_DEFAULT_CAMPAIGNS = {"(direct)", "(referral)", "(organic)"}


def get_credentials(scopes):
    """서비스 계정 자격증명을 환경변수 또는 .streamlit/secrets.toml에서 로드합니다.

    Args:
        scopes: 요청할 OAuth 스코프 목록

    Returns:
        google.oauth2 Credentials 객체
    """
    raw = os.getenv("GCP_SERVICE_ACCOUNT_JSON")
    if raw:
        info = json.loads(raw)
    elif SECRETS_PATH.exists():
        # 로컬 PC 실행용: DB 추출 스크립트와 같은 secrets.toml 사용
        secrets = tomllib.loads(SECRETS_PATH.read_text(encoding="utf-8"))
        info = dict(secrets["gcp_service_account"])
    else:
        raise RuntimeError("GCP_SERVICE_ACCOUNT_JSON 환경변수 또는 .streamlit/secrets.toml이 없습니다.")
    return Credentials.from_service_account_info(info, scopes=scopes)


def parse_date(value):
    """문자열을 date로 변환합니다. 형식이 맞지 않으면 None을 반환합니다.

    Args:
        value: 시트 셀 또는 BigQuery 타임스탬프 문자열

    Returns:
        datetime.date 또는 None
    """
    text = str(value).strip()
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def cell(row, idx):
    """행에서 idx 위치의 값을 공백 제거 후 반환합니다. 범위를 벗어나면 빈 문자열입니다.

    Args:
        row: 시트 한 행 (문자열 리스트)
        idx: 0-based 컬럼 인덱스

    Returns:
        공백이 제거된 셀 값
    """
    return row[idx].strip() if idx < len(row) else ""


def classify_channel(source, medium, campaign):
    """GA 유입 정보로 시트의 '유입 채널' 이름을 정합니다. 판단할 수 없으면 None.

    Args:
        source: GA session_source 값
        medium: GA session_medium 값
        campaign: GA session_campaign 값 (구글 DA/SA 구분에 사용)

    Returns:
        유입 채널 이름 또는 None
    """
    if source == UNMATCHED_SOURCE:
        # GA에서 유입 경로를 찾지 못한 신청은 '직접 지원'이 아니라 확인 불가로 기록
        return UNKNOWN_CHANNEL
    if (source or "").lower() == "chatgpt" and (medium or "").lower() == "da":
        # ChatGPT 광고는 광고별(캠페인·소재)로 돌리므로 별도 채널로 묶고 캠페인·소재를 기록
        return "ChatGPT DA"
    if (source, medium) == ("google", "cpc"):
        # 구글 광고는 캠페인명으로 DA와 검색광고(SA)를 구분
        if re.search(r"pmax|dgen", campaign or "", re.IGNORECASE):
            return "구글 DA"
        # B2B 교육 캠페인(b2b_education_*)과 abroad·exact 키워드 캠페인(리서처 검색 광고)은 검색 광고(SA)로 분류
        if GOOGLE_SA_RE.search(campaign or ""):
            return "구글 SA"
        return None
    if (source or "").lower().startswith(NAVER_LOGIN_SOURCE_PREFIX):
        # 네이버 로그인 페이지를 거쳐 들어온 신청은 원래 유입 경로를 알 수 없어 '직접 지원'으로 봄
        return "직접 지원"
    return CHANNEL_BY_SOURCE_MEDIUM.get((source, medium)) or CHANNEL_BY_SOURCE_MEDIUM.get((source, None))


def is_meta_ad(match):
    """GA 값에 메타 광고 흔적이 있는지 확인합니다.

    광고 ID(18자리 숫자), 'conversion_' 캠페인명, '_image/_video/_slide' 소재명 중 하나면 메타 광고로 봅니다.

    Args:
        match: BigQuery 매칭 결과 한 건

    Returns:
        메타 광고 흔적이 있으면 True
    """
    campaign = match["session_campaign"] or ""
    content = match["session_content"] or ""
    term = match["session_term"] or ""
    return (
        bool(re.fullmatch(r"\d{18}", term))
        or campaign.startswith("conversion_")
        or bool(re.search(r"_(image|video|slide)(_\d{6})?$", content, re.IGNORECASE))
    )


def shorten_name(value):
    """GA 소재명(content/term)에서 과정명, 날짜, 형식(image/video/slide)을 제거해 짧은 이름으로 만듭니다.

    예: 'aiagent_jeju1_image_260609' → 'jeju1'

    Args:
        value: GA 소재명 값

    Returns:
        줄인 소재명
    """
    parts = [p for p in (value or "").split("_") if p]
    if len(parts) >= 3:
        parts = parts[1:]
    if parts and re.fullmatch(r"\d{6}", parts[-1]):
        parts = parts[:-1]
    if len(parts) >= 2 and parts[-1].lower() in ("image", "video", "slide"):
        parts = parts[:-1]
    return "_".join(parts)


# 과정별 GA 캠페인명에 들어가는 식별 문자열 (소문자 기준)
# 여기에 없는 캠페인은 과정을 특정하지 않아 비고를 쓰지 않음 (B2B 캠페인은 별도 처리)
B2B_CAMPAIGN_KEYWORD = "b2b_education"
COURSE_CAMPAIGN_KEYWORDS = {
    "ai_researcher": ("airesearcher", "alresearcher"),
    "data_analysis": ("edata",),
    "ai_agent": ("aiagent",),
    "private_ai": ("llmengr", "privateai"),  # 신규 캠페인명(llmengr) 우선, 기존 캠페인명(privateai)도 유지
    "ai_data_intel": ("aiintelligence",),
}


def course_of_campaign(campaign):
    """GA 캠페인명으로 어느 과정의 캠페인인지 찾습니다.

    Args:
        campaign: GA session_campaign 값

    Returns:
        과정 ID 문자열 (찾지 못하면 None)
    """
    text = (campaign or "").lower()
    for course_id, keywords in COURSE_CAMPAIGN_KEYWORDS.items():
        if any(keyword in text for keyword in keywords):
            return course_id
    return None


def material_for(channel, match):
    """유입 채널에 맞는 '유입 소재 및 키워드' 값을 정합니다.

    LLM 채널은 어떤 AI 서비스(ChatGPT, Gemini 등)로 들어왔는지, 네이버 SA·구글 SA는 검색 키워드를 기록합니다.
    검색어를 확인할 수 없으면 '확인불가'로 표시해 사람이 확인할 수 있게 합니다.

    Args:
        channel: 분류된 유입 채널 이름
        match: BigQuery 매칭 결과 한 건

    Returns:
        기록할 소재/키워드 문자열 (기록하지 않는 채널이면 빈 문자열)
    """
    if channel == "메타":
        return shorten_name(match["session_content"])
    if channel == "카카오 DA":
        return shorten_name(match["session_term"])
    if channel == "구글 SA":
        # 구글 SA 키워드는 검색어(utm_term)로 기록하고, 검색어를 확인할 수 없으면 '확인불가'로 표시
        term = (match["session_term"] or "").strip()
        return "확인불가" if not term or term in GA_PLACEHOLDERS else term
    if channel == "네이버 브검":
        return match["session_term"]
    if channel == "네이버 SA":
        # 네이버 SA의 키워드 뒤에 붙는 광고 ID(_nad-…)는 제외, 검색어가 없으면 구글 SA와 같이 '확인불가'
        term = (match["session_term"] or "").split("_nad-")[0].strip()
        return "확인불가" if not term or term in GA_PLACEHOLDERS else term
    if channel == "LLM(GPT, 퍼플렉시티 등)":
        # LLM 유입은 출처(chatgpt.com, gemini.google.com 등)로 어떤 AI 서비스에서 들어왔는지 기록
        source = (match["session_source"] or "").strip().lower()
        return LLM_SOURCE_NAMES.get(source, source)
    if channel in ("커뮤니티/버티컬", "카카오 플러스친구", "ChatGPT DA"):
        # 광고 콘텐츠(GA utm_content)를 가공하지 않고 그대로 기록
        return match["session_content"]
    return ""


def campaign_for(channel, match):
    """유입 채널에 맞는 '캠페인 구분' 값을 정합니다.

    Args:
        channel: 분류된 유입 채널 이름
        match: BigQuery 매칭 결과 한 건

    Returns:
        기록할 캠페인 문자열 (기록하지 않는 채널이면 빈 문자열)
    """
    if channel in ("메타", "구글 DA", "카카오 DA", "ChatGPT DA"):
        campaign = match["session_campaign"] or ""
        if campaign in GA_DEFAULT_CAMPAIGNS:
            # GA가 붙인 기본값(유입 원본 없음)은 캠페인으로 기록하지 않음
            return ""
        # 카카오 시트 캠페인명은 'Aiffel_' 접두어 없이 기록됨
        return re.sub(r"^Aiffel_", "", campaign)
    return ""


def age_group_of(birth, apply_date):
    """생년월일과 신청일로 연령대 표기를 만듭니다 (만 나이 기준, 50대 이상은 한 묶음).

    기존 시트 값과 대조한 결과 98% 일치하는 규칙입니다.

    Args:
        birth: 생년월일 (datetime.date 또는 None)
        apply_date: 신청일 (datetime.date 또는 None)

    Returns:
        '10대', '20대', ..., '50대 이상' (정보가 없으면 빈 문자열)
    """
    if birth is None or apply_date is None:
        return ""
    age = apply_date.year - birth.year - ((apply_date.month, apply_date.day) < (birth.month, birth.day))
    if age >= 50:
        return "50대 이상"
    if age < 20:
        return "10대"
    return f"{age // 10 * 10}대"


def fetch_matched_rows(bq_client, target_date):
    """특정 날짜의 지원자-GA 매칭 결과를 BigQuery에서 가져옵니다.

    Args:
        bq_client: bigquery.Client 객체
        target_date: 처리할 지원 일자 (datetime.date)

    Returns:
        매칭 결과 dict 목록
    """
    sql = SQL_PATH.read_text(encoding="utf-8")
    job_config = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("target_date", "DATE", target_date)]
    )
    rows = bq_client.query(sql, job_config=job_config).result()
    return [dict(row.items()) for row in rows]


def fetch_pg_applicants():
    """PG에서 지원자 명단을 가져와 과정 명단의 기준으로 씁니다 (BigQuery 적재 지연·과정 변경을 반영하기 위함).

    Returns:
        신청 건마다 dict 목록 (apply_id 중복 제거). date 키는 한국 시각 신청일입니다.
    """
    env = load_env(ENV_PATH)
    rows = {}
    with psycopg.connect(
        host=env["PG_HOST"], port=int(env["PG_PORT"]), dbname=env["PG_DATABASE"],
        user=env["PG_USER"], password=env["PG_PASSWORD"], connect_timeout=15,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TIME ZONE 'Asia/Seoul'")
            cur.execute(PG_APPLICANT_SQL)
            columns = [c.name for c in cur.description]
            for values in cur.fetchall():
                row = dict(zip(columns, values))
                if row["apply_id"] in rows:
                    continue
                row["date"] = row["submitted_at"].date()
                # 전화번호의 하이픈을 제거하고 테스트 번호 목록과 비교
                row["is_test_phone"] = re.sub(r"\D", "", row.get("phone_number") or "") in TEST_PHONE_NUMBERS
                rows[row["apply_id"]] = row
    logger.info("PG 지원자 명단 %d건", len(rows))
    return list(rows.values())


def find_header_row(sheet_values, default_row):
    """헤더 행을 찾습니다. 설정된 행에 필수 컬럼이 없으면 상단 15행에서 다시 찾습니다.

    Args:
        sheet_values: worksheet.get_all_values() 결과 (2차원 리스트)
        default_row: config에 설정된 헤더 행 번호 (1-based)

    Returns:
        실제 헤더 행 번호 (1-based)
    """
    def has_required_headers(row_no):
        """해당 행에 필수 헤더가 모두 있는지 확인합니다."""
        if row_no > len(sheet_values):
            return False
        titles = [h.strip() for h in sheet_values[row_no - 1]]
        return all(title in titles for title in REQUIRED_HEADER_TITLES)

    if has_required_headers(default_row):
        return default_row
    for row_no in range(1, min(15, len(sheet_values)) + 1):
        if has_required_headers(row_no):
            logger.info("헤더 행 자동 탐지: %d행 (설정값 %d행)", row_no, default_row)
            return row_no
    raise ValueError(f"상단 15행에서 {REQUIRED_HEADER_TITLES} 헤더를 찾지 못했습니다.")


def last_data_row(sheet_values, header_row, col_index):
    """이름 또는 일자가 있는 마지막 행 번호를 반환합니다. 데이터가 없으면 헤더 행입니다.

    Args:
        sheet_values: worksheet.get_all_values() 결과 (2차원 리스트)
        header_row: 헤더 행 번호 (1-based)
        col_index: 컬럼 키별 0-based 인덱스

    Returns:
        마지막 데이터 행 번호 (1-based)
    """
    last = header_row
    for row_no, row in enumerate(sheet_values[header_row:], start=header_row + 1):
        if cell(row, col_index["name"]) or cell(row, col_index["date"]):
            last = row_no
    return last


def date_separator_of(sheet_values, header_row, col_index):
    """기존 일자 셀의 구분 기호('-', '.', '/')를 찾습니다. 찾지 못하면 '-'입니다.

    Args:
        sheet_values: worksheet.get_all_values() 결과 (2차원 리스트)
        header_row: 헤더 행 번호 (1-based)
        col_index: 컬럼 키별 0-based 인덱스

    Returns:
        날짜 구분 기호 문자열
    """
    for row in reversed(sheet_values[header_row:]):
        text = cell(row, col_index["date"])
        if parse_date(text):
            for sep in (".", "/", "-"):
                if sep in text:
                    return sep
    return "-"


def format_date(day, sep):
    """date를 시트 일자 표기(YYYY{sep}MM{sep}DD) 문자열로 바꿉니다.

    Args:
        day: 날짜 (datetime.date)
        sep: 구분 기호

    Returns:
        표기에 맞춘 날짜 문자열
    """
    return f"{day:%Y}{sep}{day:%m}{sep}{day:%d}"


def can_write_ga(current, value, field, refresh, last_auto):
    """유입 정보 칸을 새 GA 값으로 써도 되는지 판단합니다.

    - 칸이 비어 있으면 쓴다.
    - 다시 확인 대상(REFRESH_APPLICANTS)이면 값이 다를 때 덮어쓴다.
    - 현재 값이 자동 기록 내역과 같으면(사람이 고치지 않은 자동 입력값) 새 값이 다를 때 덮어쓴다.
    - 그 밖(사람이 직접 입력한 값)은 건드리지 않는다.

    Args:
        current: 시트의 현재 값
        value: 새로 계산한 GA 값
        field: 항목 이름 (channel, material, campaign)
        refresh: 다시 확인 대상 여부
        last_auto: 마지막으로 자동 기록한 값 (없으면 None)

    Returns:
        쓰면 True
    """
    if not current:
        return True
    if current == value:
        return False
    if refresh and field in REFRESHABLE_FIELDS:
        return True
    return last_auto is not None and current == last_auto


def read_sheet_values_with_retry(gs_client, cohort, attempts=4, sheet_name=None):
    """시트 전체 값을 읽습니다. 분당 읽기 한도(429) 초과 시 대기 후 다시 시도합니다.

    Args:
        gs_client: gspread 클라이언트
        cohort: COURSES의 기수 설정 dict (sheet_id, sheet_name 포함)
        attempts: 최대 시도 횟수
        sheet_name: 읽을 탭 이름 (None이면 cohort의 기본 탭)

    Returns:
        시트 값 2차원 리스트. 모든 시도가 실패하면 마지막 예외를 다시 던집니다.
    """
    tab = sheet_name or cohort["sheet_name"]
    return call_with_quota_retry(
        lambda: gs_client.open_by_key(cohort["sheet_id"]).worksheet(tab).get_all_values(), attempts=attempts)


def open_worksheet_with_retry(gs_client, cohort, attempts=4):
    """기수 시트 탭을 엽니다. 분당 읽기 한도(429) 초과 시 대기 후 다시 시도합니다.

    Args:
        gs_client: gspread 클라이언트
        cohort: COURSES의 기수 설정 dict (sheet_id, sheet_name 포함)
        attempts: 최대 시도 횟수

    Returns:
        gspread Worksheet 객체
    """
    return call_with_quota_retry(
        lambda: gs_client.open_by_key(cohort["sheet_id"]).worksheet(cohort["sheet_name"]), attempts=attempts)


def call_with_quota_retry(func, attempts=4):
    """Google Sheets 호출을 실행하고, 429(읽기 한도) 오류면 대기 후 재시도합니다.

    Args:
        func: 인자 없이 호출할 함수
        attempts: 최대 시도 횟수

    Returns:
        func의 반환값. 모든 시도가 실패하면 마지막 예외를 다시 던집니다.
    """
    for attempt in range(1, attempts + 1):
        try:
            return func()
        except gspread.exceptions.APIError as error:
            if "429" not in str(error) or attempt == attempts:
                raise
            wait = 20 * attempt
            logger.warning("시트 읽기 한도 초과, %d초 후 재시도 (%d/%d)", wait, attempt, attempts)
            time.sleep(wait)


def find_transfer_candidates(sheet_values, header_row):
    """시트에서 사유가 '이관'이고 '타 과정으로 이관' 칸이 빈 행을 찾습니다.

    날짜 범위와 무관하게 시트 전체를 봅니다. 명단 대조(PG)와 독립적으로 동작합니다.

    Args:
        sheet_values: worksheet.get_all_values() 결과 (2차원 리스트)
        header_row: 헤더 행 번호 (1-based, 기본값)

    Returns:
        [{"name", "apply_date", "row"}] 목록 (row는 1-based 시트 행 번호)
    """
    header_row = find_header_row(sheet_values, header_row)
    headers = [h.strip() for h in sheet_values[header_row - 1]]
    if "사유" not in headers or "신청자 이름" not in headers or "일자" not in headers:
        return []
    reason_col = headers.index("사유")
    name_col = headers.index("신청자 이름")
    date_col = headers.index("일자")
    course_col = next((headers.index(h) for h in TRANSFER_COURSE_HEADERS if h in headers), None)

    found = []
    for row_no, row in enumerate(sheet_values[header_row:], start=header_row + 1):
        name = cell(row, name_col)
        date = parse_date(cell(row, date_col))
        if not name or not date:
            continue
        if cell(row, reason_col) != TRANSFER_REASON:
            continue
        if course_col is not None and cell(row, course_col):
            # 이관 과정이 이미 기록된 행은 제외
            continue
        found.append({"name": name, "apply_date": date, "row": row_no})
    return found


# 사업팀 검토 시트(2.3)의 탭 이름. 서류·인터뷰 단계 이관 여부를 사업팀이 직접 기록하는 곳입니다 (수정 금지 탭, 읽기만 함)
REVIEW_TAB = "2.3 사업팀 시트(수정 금지)"
REVIEW_HEADER_SEARCH_ROWS = 10  # 2.3 탭 헤더 행을 찾을 상단 행 수


def is_manual_hold(course_id, name, date):
    """자동 반영 보류 대상(사람이 직접 관리하는 신청 건)인지 확인합니다.

    Args:
        course_id: 과정 ID (예: 'private_ai')
        name: 신청자 이름 (공백 제거된 값)
        date: 신청일 (datetime.date)

    Returns:
        MANUAL_HOLD_APPLICANTS에 등록된 건이면 True
    """
    return (course_id, name, date) in MANUAL_HOLD_APPLICANTS


def find_review_transfers(review_values):
    """2.3 사업팀 시트에서 이관된 신청자의 (이름, 신청일) 목록을 찾습니다.

    '이관'으로 보는 기준은 서류/인터뷰 '사유' 칸에 '이관'이 적혀 있거나 '이관여부' 칸이 'O'인 경우입니다.
    날짜 범위와 무관하게 시트 전체를 봅니다.

    Args:
        review_values: 2.3 탭 get_all_values() 결과 (2차원 리스트)

    Returns:
        [{"name", "apply_date"}] 목록. 헤더를 찾지 못하면 빈 목록을 반환합니다.
    """
    return [{"name": item["name"], "apply_date": item["apply_date"]}
            for item in scan_review_transfers(review_values)]


def scan_review_transfers(review_values):
    """find_review_transfers와 같은 기준으로 이관 건을 찾고, 신청 시각(applied_at)도 함께 돌려줍니다.

    Args:
        review_values: 2.3 탭 get_all_values() 결과 (2차원 리스트)

    Returns:
        [{"name", "apply_date", "applied_at"}] 목록 (applied_at은 시각이 없으면 None)
    """
    header_idx = None
    for idx, row in enumerate(review_values[:REVIEW_HEADER_SEARCH_ROWS]):
        names = [h.strip() for h in row]
        if "이름" in names and any(title in names for title in REVIEW_DATE_HEADERS):
            header_idx = idx
            break
    if header_idx is None:
        logger.warning("2.3 탭에서 헤더(이름 + %s)를 찾지 못해 이관 목록을 비웁니다", REVIEW_DATE_HEADERS)
        return []

    headers = [h.strip() for h in review_values[header_idx]]
    name_col = headers.index("이름")
    date_col = next(headers.index(title) for title in REVIEW_DATE_HEADERS if title in headers)
    reason_cols = [i for i, h in enumerate(headers) if h == "사유"]
    flag_cols = [i for i, h in enumerate(headers) if h == "이관여부"]
    age_col = headers.index("나이") if "나이" in headers else None

    found = []
    seen = set()
    for row in review_values[header_idx + 1:]:
        name = cell(row, name_col)
        # 일자 칸은 '2026.10.18 07:08' 형식이므로 날짜 부분만 잘라 변환합니다
        date = parse_date(cell(row, date_col)[:10].replace(".", "-"))
        if not name or not date:
            continue
        is_transfer = any(cell(row, c) == TRANSFER_REASON for c in reason_cols) \
            or any(cell(row, c) == "O" for c in flag_cols)
        if not is_transfer or (name, date) in seen:
            continue
        seen.add((name, date))
        found.append({
            "name": name,
            "apply_date": date,
            "applied_at": parse_review_datetime(cell(row, date_col)),
            "age": parse_sheet_age(cell(row, age_col)) if age_col is not None else None,
        })
    return found


AGE_RE = re.compile(r"(\d+)\s*세")


def parse_sheet_age(text):
    """2.3 나이 칸('45세' 형식)을 정수로 변환합니다. 형식이 다르면 None.

    Args:
        text: 2.3 탭 나이 칸 값

    Returns:
        나이(int) 또는 None
    """
    match = AGE_RE.search(text or "")
    return int(match.group(1)) if match else None


def korean_age(birth, on_date):
    """생년월일과 기준일로 만 나이를 구합니다.

    Args:
        birth: 생년월일 (datetime.date)
        on_date: 기준일 (신청일, datetime.date)

    Returns:
        만 나이(int)
    """
    return on_date.year - birth.year - ((on_date.month, on_date.day) < (birth.month, birth.day))


def find_age_mismatches(review_items, birth_map):
    """2.3 나이가 내부 DB 생년월일과 맞지 않는 이관 건을 찾습니다 (동명이인을 같은 사람으로 잘못 묶는 것 방지).

    만 나이 기준 ±1살까지는 허용합니다 (연 나이·사업팀 반올림 차이). 같은 (이름, 신청일)에 생년월일이
    여럿이면 하나라도 맞으면 통과시킵니다. DB에 없거나 2.3에 나이가 없으면 확인하지 않습니다.

    Args:
        review_items: scan_review_transfers 결과 목록
        birth_map: fetch_birth_map 결과 {(이름, 신청일): set(생년월일)}

    Returns:
        {(이름, 신청일): (2.3 나이, [DB 생년월일 문자열])} dict. 맞지 않는 건만 담습니다.
    """
    mismatches = {}
    for item in review_items:
        key = (item["name"], item["apply_date"])
        births = birth_map.get(key)
        if item.get("age") is None or not births:
            continue
        if any(abs(item["age"] - korean_age(birth, item["apply_date"])) <= 1 for birth in births):
            continue
        mismatches[key] = (item["age"], sorted(str(b) for b in births))
    return mismatches


def fetch_birth_map(bq_client):
    """내부 DB 신청 기록에서 (이름, 신청일)별 생년월일 집합을 읽습니다.

    Args:
        bq_client: bigquery.Client 객체

    Returns:
        {(이름, 신청일): set(datetime.date)} dict
    """
    sql = """
    SELECT name, DATE(CAST(submitted_at AS TIMESTAMP)) AS apply_date, applicant_birth
    FROM `modulabs-ga-workspace.Modulabs_internal_DB.KDT_Daily_Apply`
    WHERE name IS NOT NULL AND applicant_birth IS NOT NULL
    """
    birth_map = defaultdict(set)
    for row in bq_client.query(sql).result():
        birth = row["applicant_birth"]
        if isinstance(birth, str):
            birth = dt.date.fromisoformat(birth[:10])
        birth_map[(row["name"].strip(), row["apply_date"])].add(birth)
    return dict(birth_map)


def parse_review_datetime(text):
    """2.3 일자 칸('2026.12.07 00:53' 형식)을 KST 기준 datetime으로 변환합니다. 시각이 없거나 형식이 다르면 None.

    Args:
        text: 2.3 탭 일자 칸 값

    Returns:
        datetime (KST, tzinfo 포함) 또는 None
    """
    value = (text or "").strip()
    for fmt in ("%Y.%m.%d %H:%M", "%Y-%m-%d %H:%M"):
        try:
            return dt.datetime.strptime(value, fmt).replace(tzinfo=KST)
        except ValueError:
            continue
    return None


def build_review_transfer_updates(sheet_values, header_row, review_transfers, only_names=None, transfer_targets=None,
                                  label=""):
    """2.3에서 이관된 신청자를 2.2 시트에 반영할 셀 업데이트를 만듭니다.

    - 2.2에 같은 (이름, 일자) 행이 있으면 사유 칸이 비어 있을 때만 '이관'을 씁니다.
      이미 다른 사유(탈락 등)가 적혀 있으면 덮어쓰지 않고 확인 목록에 남깁니다.
    - 2.2에 행이 없으면 시트 맨 아래에 일자·이름·사유 '이관'으로 행을 추가합니다.
      PG에 신청 기록이 없는 2.3 전용 이관 건이 대상입니다. 나머지 칸은 비워 두고 확인 목록에 남깁니다.
    - 이관 도착 과정(transfer_targets)을 알면 '타 과정으로 이관' 칸이 비어 있을 때만 과정 이름을 씁니다.
    날짜 범위 제한 없이 모든 이관 건을 대상으로 합니다.

    Args:
        sheet_values: 2.2 탭 get_all_values() 결과 (2차원 리스트)
        header_row: 2.2 헤더 행 번호 (1-based)
        review_transfers: find_review_transfers 결과 목록
        only_names: 이 이름들만 처리 (None이면 전체)
        transfer_targets: {(이름, 일자): 이관 도착 과정 이름} dict (없으면 과정 칸은 건드리지 않음)
        label: 확인 목록 문구에 붙일 과정·기수 이름 (예: data_analysis 10기). 메일에서 과정을 알아볼 수 있게 함

    Returns:
        (updates, notes, marked, format_src, appended_rows): batch_update용 dict 목록, 확인 목록 문구 목록,
        이관으로 표시·추가할 항목 목록 [{"name", "apply_date", "row", "appended"}],
        서식을 복사할 기존 마지막 행 번호, 새로 추가한 행 번호 목록
    """
    header_row = find_header_row(sheet_values, header_row)
    headers = [h.strip() for h in sheet_values[header_row - 1]]
    needed = {key: TARGET_HEADERS[key] for key in ("date", "name", "reason")}
    if any(title not in headers for title in needed.values()):
        return [], [], [], None, []
    col_index = {key: headers.index(title) for key, title in needed.items()}
    # 이관 과정 칸은 시트에 없을 수 있어 선택 사항
    course_col = next((headers.index(h) for h in TRANSFER_COURSE_HEADERS if h in headers), None)
    transfer_targets = transfer_targets or {}

    # (이름, 날짜) → 2.2 시트 행 번호 목록
    sheet_index = defaultdict(list)
    for row_no, row in enumerate(sheet_values[header_row:], start=header_row + 1):
        name = cell(row, col_index["name"])
        date = parse_date(cell(row, col_index["date"]))
        if name and date:
            sheet_index[(name, date)].append(row_no)

    # 행 추가 위치: 기존 데이터 마지막 행 다음
    format_src = last_data_row(sheet_values, header_row, col_index)
    next_row = format_src + 1
    date_sep = date_separator_of(sheet_values, header_row, col_index)
    appended_rows = []
    appended = set()

    # 확인 목록 문구 앞에 과정·기수를 붙여 메일에서 어느 과정인지 바로 보이게 함
    prefix = f"{label} " if label else ""
    updates, notes, marked = [], [], []
    for item in review_transfers:
        name, date = item["name"], item["apply_date"]
        if only_names and name not in only_names:
            continue
        target = transfer_targets.get((name, date))
        row_nos = sheet_index.get((name, date), [])
        if not row_nos:
            if (name, date) in appended:
                continue
            appended.add((name, date))
            new_values = {"date": format_date(date, date_sep), "name": name, "reason": TRANSFER_REASON}
            for key, value in new_values.items():
                updates.append({"range": rowcol_to_a1(next_row, col_index[key] + 1), "values": [[value]]})
            if target and course_col is not None:
                updates.append({"range": rowcol_to_a1(next_row, course_col + 1), "values": [[target]]})
            appended_rows.append(next_row)
            marked.append({"name": name, "apply_date": date, "row": next_row, "appended": True})
            next_row += 1
            continue
        if len(row_nos) != 1:
            notes.append(f"[이관 반영 확인] {prefix}2.3 이관 {name} {date}: 2.2 시트 매칭 {len(row_nos)}건 - 수동 확인 필요")
            continue
        row_no = row_nos[0]
        row = sheet_values[row_no - 1]
        reason = cell(row, col_index["reason"])
        if reason == TRANSFER_REASON:
            # 사유는 이미 이관이므로 도착 과정 칸만 비어 있으면 채움
            if target and course_col is not None and not cell(row, course_col):
                updates.append({"range": rowcol_to_a1(row_no, course_col + 1), "values": [[target]]})
            continue
        if reason:
            notes.append(f"[사유 충돌] {prefix}2.3 이관 {name} {date}: 2.2 {row_no}행 사유 '{reason}' 유지 (이관 표시 안 함 - 확인 필요)")
            continue
        if target and course_col is not None and not cell(row, course_col):
            updates.append({"range": rowcol_to_a1(row_no, course_col + 1), "values": [[target]]})
        updates.append({"range": rowcol_to_a1(row_no, col_index["reason"] + 1), "values": [[TRANSFER_REASON]]})
        marked.append({"name": name, "apply_date": date, "row": row_no, "appended": False})
    return updates, notes, marked, format_src, appended_rows


def build_updates(sheet_values, header_row, matched_rows, skip_fields=frozenset(), auto_log=None, course_id=None,
                  db_keys=None, check_start=None, check_end=None, only_names=None,
                  transfer_in=frozenset(), transfer_targets=None):
    """매칭 결과로 시트에 쓸 셀 업데이트 목록을 만듭니다.

    transfer_in에 든 (이름, 일자)는 다른 과정에서 이관 입과한 건이라 유입 채널을 '타 과정에서 이관'으로 씁니다.
    transfer_targets는 {(이름, 일자): 이관 도착 과정 이름}이며, 명단 대조로 '이관' 표시하는 행의 과정 칸을 채웁니다.

    db_keys가 주어지면 명단 대조도 합니다. 기간 안의 시트 행 중 DB에 없는 (이름, 신청일)은
    '사라진 신청자'로 보고 사유 칸에 '이관'을 적습니다. 행은 지우지 않으며, 사유가 이미 있으면 건드리지 않습니다.

    Args:
        sheet_values: worksheet.get_all_values() 결과 (2차원 리스트)
        header_row: 헤더 행 번호 (1-based)
        matched_rows: 해당 과정/기수의 BigQuery 매칭 결과 목록 (_ga_ready 표시 포함)
        skip_fields: 기록하지 않을 필드 집합 (예: 재직자 과정의 campaign)
        auto_log: {(이름, 신청일, 항목): 마지막 자동 기록 값} dict
        course_id: 이 시트가 속한 과정 ID (다른 과정 캠페인 유입 여부 판단에 사용)
        db_keys: DB에 있는 (이름, 신청일) 집합. None이면 명단 대조를 하지 않음
        check_start: 명단 대조 시작일 (datetime.date, 포함)
        check_end: 명단 대조 종료일 (datetime.date, 포함)
        only_names: 이 이름들만 처리 (None이면 전체). 특정 신청자만 수동으로 반영할 때 사용

    Returns:
        (updates, skipped, written, format_src, appended_rows, transferred): gspread batch_update용 dict 목록,
        건너뛴 사유 목록, 자동 기록 로그에 남길 항목 목록, 서식을 복사할 기존 마지막 행 번호,
        새로 추가할 행 번호 목록, 이관으로 표시한 행 목록
    """
    auto_log = auto_log or {}
    header_row = find_header_row(sheet_values, header_row)
    headers = [h.strip() for h in sheet_values[header_row - 1]]
    col_index = {}
    for key, title in TARGET_HEADERS.items():
        if key in skip_fields:
            continue
        if title in headers:
            col_index[key] = headers.index(title)
        elif key in OPTIONAL_FIELDS:
            # 선택 컬럼이 없는 시트는 해당 칸만 기록하지 않음
            logger.warning("'%s' 컬럼이 없어 이 칸은 기록하지 않습니다.", title)
        else:
            raise ValueError(f"시트에 '{title}' 컬럼이 없습니다. {header_row}행 헤더: {headers}")
    # 이관 과정 칸은 시트에 없을 수 있어 선택 사항
    course_idx = next((headers.index(h) for h in TRANSFER_COURSE_HEADERS if h in headers), None)

    # (이름, 날짜) → 시트 행 번호 목록 인덱스
    sheet_index = defaultdict(list)
    for row_no, row in enumerate(sheet_values[header_row:], start=header_row + 1):
        name = cell(row, col_index["name"])
        date = parse_date(cell(row, col_index["date"]))
        if name and date:
            sheet_index[(name, date)].append(row_no)

    # 신규 신청자는 데이터 맨 아래 다음 행에 추가 (일자 표기는 기존 행 형식과 맞춤)
    format_src = last_data_row(sheet_values, header_row, col_index)
    next_row = format_src + 1
    date_sep = date_separator_of(sheet_values, header_row, col_index)

    updates = []
    skipped = []
    written = []
    appended = set()
    appended_rows = []
    for match in matched_rows:
        name = match["name"].strip()
        if only_names and name not in only_names:
            continue
        date = parse_date(match["db_submitted_at"])
        ga_on = match.get("_ga_ready", False)
        channel = classify_channel(match["session_source"], match["session_medium"], match["session_campaign"])
        if (match["session_source"], match["session_medium"]) == ("modulabs", "board_all") and course_id \
                and COURSES[course_id]["type"] == "employed":
            # 모두연 홈페이지 유입은 재직자 과정에서만 '모두연 홈페이지', 나머지 과정은 '모두연 배너'
            channel = "모두연 홈페이지"
        if (name, date) in transfer_in:
            # 다른 과정에서 이관 입과한 신청자는 GA 출처와 무관하게 '타 과정에서 이관'으로 기록 (수동 입력값은 can_write_ga가 보호)
            channel = TRANSFER_IN_CHANNEL
        material = None
        if (match["session_source"], match["session_medium"]) == ("twitter", "board_all") and course_id == "ai_data_intel":
            # 데이터 인텔리전스의 X(트위터) 게시물 유입은 '기타(유가)' 채널, 소재 및 키워드는 'X(dandan)'으로 기록
            channel = "기타(유가)"
            material = "X(dandan)"
        if channel == "직접 지원" and is_meta_ad(match):
            # GA가 출처를 놓쳤지만 메타 광고 흔적이 있으면 메타로 분류
            channel = "메타"
        origin = course_of_campaign(match["session_campaign"])
        note = ""
        if B2B_CAMPAIGN_KEYWORD in (match["session_campaign"] or "").lower():
            # B2B 캠페인은 특정 과정이 아니므로 별도 표기
            note = "B2B 캠페인으로 유입"
        elif origin and course_id and origin != course_id:
            # 다른 과정 캠페인으로 들어온 신청자는 비고에 출처 과정을 적음
            note = f"{COURSES[origin]['name']} 캠페인으로 유입"
        values = {
            "channel": channel or "",
            "material": material or material_for(channel, match),
            "campaign": campaign_for(channel, match),
            "age": age_group_of(match.get("applicant_birth"), date),
            "note": note,
        }
        row_nos = sheet_index.get((name, date), [])

        if not row_nos:
            if (name, date) in appended:
                continue
            appended.add((name, date))
            new_values = {"date": format_date(date, date_sep), "name": name, **values}
            for field, value in new_values.items():
                if field not in col_index or not value or value in GA_PLACEHOLDERS:
                    continue
                if field in GA_FIELDS and not ga_on:
                    continue
                updates.append({
                    "range": rowcol_to_a1(next_row, col_index[field] + 1),
                    "values": [[value]],
                })
                if field in GA_FIELDS:
                    written.append({"name": name, "apply_date": date, "field": field, "value": value})
            logger.info("신규 행 추가: %d행 %s %s (채널: %s)", next_row, date, name, channel or "미분류")
            appended_rows.append(next_row)
            next_row += 1
            continue

        if len(row_nos) != 1:
            skipped.append(f"{name} {date}: 시트 매칭 {len(row_nos)}건")
            continue

        row_no = row_nos[0]
        row = sheet_values[row_no - 1]
        refresh = name in REFRESH_APPLICANTS.get(date.isoformat(), set())
        for field, value in values.items():
            if field not in col_index or not value or value in GA_PLACEHOLDERS:
                continue
            current = cell(row, col_index[field])
            if field in GA_FIELDS:
                if not ga_on:
                    continue
                last_auto = auto_log.get((name, date.isoformat(), field))
                if not can_write_ga(current, value, field, refresh, last_auto):
                    continue
                written.append({"name": name, "apply_date": date, "field": field, "value": value})
            elif current:
                # 기본 정보(연령대)는 비어 있을 때만 채움
                continue
            updates.append({
                "range": rowcol_to_a1(row_no, col_index[field] + 1),
                "values": [[value]],
            })

    # 명단 대조: DB에서 사라진 기존 신청자는 삭제하지 않고 사유를 '이관'으로 표시
    transferred = []
    if db_keys is not None and "reason" in col_index:
        for row_no, row in enumerate(sheet_values[header_row:], start=header_row + 1):
            name = cell(row, col_index["name"])
            date = parse_date(cell(row, col_index["date"]))
            if not name or not date:
                continue
            if only_names and name not in only_names:
                continue
            if (check_start and date < check_start) or (check_end and date > check_end):
                continue
            if is_test_applicant(name) or (name, date) in db_keys:
                continue
            reason_text = cell(row, col_index["reason"])
            target = (transfer_targets or {}).get((name, date))
            if target and course_idx is not None and reason_text in ("", TRANSFER_REASON) \
                    and not cell(row, course_idx):
                # 이관 도착 과정을 알면 과정 칸을 채움 (탈락 등 다른 사유가 있거나 이미 적힌 값은 건드리지 않음)
                updates.append({"range": rowcol_to_a1(row_no, course_idx + 1), "values": [[target]]})
            if reason_text == TRANSFER_REASON:
                # 이미 이관으로 표시된 행은 사유를 바꾸지 않음 (메일 확인 목록은 아래에서 따로 모음)
                continue
            if reason_text:
                # 탈락·포기 등 사유가 이미 적힌 행은 덮어쓰지 않음
                skipped.append(f"{name} {date}: DB에 없음 (사유 '{cell(row, col_index['reason'])}' 유지)")
                continue
            updates.append({
                "range": rowcol_to_a1(row_no, col_index["reason"] + 1),
                "values": [[TRANSFER_REASON]],
            })
            transferred.append({"name": name, "apply_date": date, "row": row_no})
            logger.info("이관 표시: %d행 %s %s", row_no, date, name)

    return updates, skipped, written, format_src, appended_rows, transferred


def copy_row_formats(worksheet, src_row, dst_rows):
    """기존 데이터 행의 서식과 드롭다운(데이터 유효성)을 새로 추가한 행에 복사합니다.

    새 행에는 유입 채널 드롭다운이 없어 칩 서식이 적용되지 않으므로, 바로 위 기존 행의 서식을 그대로 가져옵니다.

    Args:
        worksheet: gspread Worksheet 객체
        src_row: 서식을 가져올 기존 행 번호 (1-based)
        dst_rows: 서식을 적용할 행 번호 목록 (1-based)
    """
    if not dst_rows:
        return
    requests = []
    for dst_row in dst_rows:
        for paste_type in ("PASTE_FORMAT", "PASTE_DATA_VALIDATION"):
            requests.append({
                "copyPaste": {
                    "source": {
                        "sheetId": worksheet.id,
                        "startRowIndex": src_row - 1,
                        "endRowIndex": src_row,
                        "startColumnIndex": 0,
                        "endColumnIndex": worksheet.col_count,
                    },
                    "destination": {
                        "sheetId": worksheet.id,
                        "startRowIndex": dst_row - 1,
                        "endRowIndex": dst_row,
                        "startColumnIndex": 0,
                        "endColumnIndex": worksheet.col_count,
                    },
                    "pasteType": paste_type,
                }
            })
    worksheet.spreadsheet.batch_update({"requests": requests})


def is_test_applicant(name):
    """테스트 신청자인지 확인합니다.

    이름에 '테스트' 또는 'test'(대소문자 무시)가 들어가거나 제외 목록에 있으면 True입니다.

    Args:
        name: 신청자 이름

    Returns:
        테스트 신청자이면 True
    """
    name = (name or "").strip()
    return "테스트" in name or "test" in name.lower() or name in EXCLUDED_NAMES


def ga_ready(bq_client, day):
    """해당 날짜의 GA 일별 데이터가 준비되었는지 확인합니다.

    Args:
        bq_client: bigquery.Client 객체
        day: 확인할 날짜 (datetime.date)

    Returns:
        GA 일별 테이블이 있으면 True
    """
    try:
        bq_client.get_table(f"{GA_EVENTS_DATASET}.events_{day:%Y%m%d}")
        return True
    except NotFound:
        return False


def ensure_log_table(bq_client):
    """자동 기록 로그 테이블이 없으면 만듭니다.

    Args:
        bq_client: bigquery.Client 객체
    """
    try:
        bq_client.get_table(LOG_TABLE_ID)
    except NotFound:
        schema = [
            bigquery.SchemaField("written_at", "TIMESTAMP"),
            bigquery.SchemaField("course_id", "STRING"),
            bigquery.SchemaField("semester", "INTEGER"),
            bigquery.SchemaField("apply_date", "DATE"),
            bigquery.SchemaField("name", "STRING"),
            bigquery.SchemaField("field", "STRING"),
            bigquery.SchemaField("value", "STRING"),
        ]
        bq_client.create_table(bigquery.Table(LOG_TABLE_ID, schema=schema))
        logger.info("자동 기록 로그 테이블을 만들었습니다: %s", LOG_TABLE_ID)


def fetch_auto_log(bq_client):
    """자동 기록 로그에서 (이름, 신청일, 항목)별 마지막 자동 기록 값을 가져옵니다.

    Args:
        bq_client: bigquery.Client 객체

    Returns:
        {(이름, 신청일 ISO 문자열, 항목): 값} dict
    """
    query = f"""
        SELECT name, CAST(apply_date AS STRING) AS apply_date, field, value
        FROM `{LOG_TABLE_ID}`
        QUALIFY ROW_NUMBER() OVER (
            PARTITION BY name, apply_date, field ORDER BY written_at DESC
        ) = 1
    """
    return {(r["name"], r["apply_date"], r["field"]): r["value"] for r in bq_client.query(query).result()}


def append_auto_log(bq_client, course_id, semester, entries):
    """자동 기록한 유입 정보를 로그 테이블에 추가합니다.

    Args:
        bq_client: bigquery.Client 객체
        course_id: 과정 ID
        semester: 기수
        entries: build_updates가 반환한 written 목록
    """
    if not entries:
        return
    written_at = dt.datetime.now(dt.timezone.utc).isoformat()
    rows = [
        {
            "written_at": written_at,
            "course_id": course_id,
            "semester": semester,
            "apply_date": e["apply_date"].isoformat(),
            "name": e["name"],
            "field": e["field"],
            "value": e["value"],
        }
        for e in entries
    ]
    job_config = bigquery.LoadJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_APPEND)
    bq_client.load_table_from_json(rows, LOG_TABLE_ID, job_config=job_config).result()


def group_by_cohort(bq_client, start, end, ready):
    """기간 내 매칭 결과를 (과정ID, 기수) 단위로 묶습니다.

    Args:
        bq_client: bigquery.Client 객체
        start: 시작일 (datetime.date, 포함)
        end: 종료일 (datetime.date, 포함)
        ready: {날짜: GA 준비 여부} dict

    Returns:
        {(과정ID, 기수): 매칭 결과 목록} dict
    """
    grouped = defaultdict(list)
    day = start
    while day <= end:
        if day < APPLY_START_DATE:
            logger.info("%s는 반영 시작일(%s) 이전이라 건너뜀", day, APPLY_START_DATE)
            day += dt.timedelta(days=1)
            continue
        for row in fetch_matched_rows(bq_client, day):
            if is_test_applicant(row["name"]):
                logger.info("테스트 데이터 제외: %s", row["name"])
                continue
            course_id = COURSE_MAPPING.get(row["course"])
            if course_id is None:
                logger.info("미매핑 과정 건너뜀: %s (%s)", row["course"], row["name"])
                continue
            row["_ga_ready"] = ready.get(day, False)
            grouped[(course_id, int(row["semester"]))].append(row)
        logger.info("%s 매칭 조회 완료 (GA 준비: %s)", day, ready.get(day, False))
        day += dt.timedelta(days=1)
    return grouped


def parse_cli_date(text):
    """CLI 인자 YYYY-MM-DD를 date로 변환합니다.

    Args:
        text: 날짜 문자열

    Returns:
        datetime.date
    """
    return dt.datetime.strptime(text, "%Y-%m-%d").date()


def needs_birth_check(course_id, semester, name, birth):
    """생년월일 없음 항목을 사람 확인 대상으로 볼지 판단합니다.

    Args:
        course_id: 과정 id
        semester: 기수 (정수)
        name: 신청자 이름 (공백 제거된 값)
        birth: PG 생년월일 (없으면 빈 값)

    Returns:
        생년월일이 없고 아직 확인 완료되지 않은 신청자면 True
    """
    return not birth and (course_id, semester, name) not in BIRTH_CONFIRMED_MISSING


def fetch_recruit_end_dates(bq_client):
    """과정·기수별 모집 마감일을 구합니다.

    COHORT_SETTINGS에 recruit_end가 있으면 그 값을, 없으면 2.1 시트 마지막 일자(BigQuery 적재본)를 씁니다.
    대시보드의 모집 마감일 기본값과 같은 기준입니다.

    Args:
        bq_client: bigquery.Client 객체

    Returns:
        {(과정 id, 기수): datetime.date} dict. 조회에 실패하면 빈 dict (확인 목록을 줄이지 않음)
    """
    ends = {}
    try:
        query = (f"SELECT course_id, semester, MAX(date) AS last_date "
                 f"FROM `{DAILY_INFLOW_TABLE_ID}` GROUP BY course_id, semester")
        for row in bq_client.query(query).result():
            if row["last_date"] is not None:
                ends[(row["course_id"], int(row["semester"]))] = row["last_date"]
    except Exception:
        logger.exception("2.1 시트 마지막 일자 조회 실패: 모집 마감 기준 제외를 건너뜁니다")
        return {}
    for key, setting in COHORT_SETTINGS.items():
        if setting.get("recruit_end"):
            ends[key] = dt.date.fromisoformat(setting["recruit_end"])
    return ends


def months_before(day, months):
    """날짜에서 지정한 개월 수만큼 앞선 날짜를 구합니다 (말일 보정 포함).

    Args:
        day: 기준 날짜 (datetime.date)
        months: 뺄 개월 수

    Returns:
        datetime.date
    """
    month_index = day.year * 12 + day.month - 1 - months
    year, month = divmod(month_index, 12)
    month += 1
    return dt.date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def drop_closed_cohort_notes(human_check, recruit_ends, today):
    """모집 마감 후 RECRUIT_CLOSED_MONTHS개월 이상 지난 과정·기수의 확인 항목을 뺍니다.

    Args:
        human_check: 확인 필요 문구 목록
        recruit_ends: fetch_recruit_end_dates()가 반환한 {(과정 id, 기수): 마감일} dict
        today: 메일 발송 기준일 (datetime.date)

    Returns:
        남길 확인 필요 문구 목록
    """
    cutoff = months_before(today, RECRUIT_CLOSED_MONTHS)
    kept = []
    for line in human_check:
        match = HUMAN_CHECK_LABEL_PATTERN.match(line)
        end = recruit_ends.get((match.group(1), int(match.group(2)))) if match else None
        if end is not None and end <= cutoff:
            continue
        kept.append(line)
    return kept


def cohort_label(course_cohort):
    """(과정ID, 기수)를 사람이 읽는 과정 이름으로 바꿉니다. 예: ('ai_researcher', 20) → 'AI리서처 20기'

    Args:
        course_cohort: (과정ID, 기수) 튜플

    Returns:
        과정 이름과 기수를 합친 문자열 (과정 정보가 없으면 과정ID를 그대로 씀)
    """
    course_id, semester = course_cohort
    name = COURSES.get(course_id, {}).get("name", course_id)
    return f"{name} {semester}기"


def build_transfer_links(origin_transfers, pg_index):
    """2.3 이관 건마다 도착 과정(PG상 현재 신청 과정)을 찾습니다.

    도착 과정이 정확히 하나일 때만 연결합니다. 없거나 여럿이면 자동으로 정하지 않고 과정 칸을 비워 둡니다.

    Args:
        origin_transfers: [((과정ID, 기수), {"name", "apply_date"})] 이관이 나간 과정 기준 목록
        pg_index: {(이름, 신청일): {(과정ID, 기수), ...}} PG 명단의 신청 과정 색인

    Returns:
        (targets, transfer_in): targets는 {(이름, 신청일): 도착 과정 이름},
        transfer_in은 {(과정ID, 기수): {(이름, 신청일), ...}} (도착 과정에서 이관 입과 채널을 쓸 건)
    """
    targets = {}
    transfer_in = defaultdict(set)
    for origin, item in origin_transfers:
        key = (item["name"], item["apply_date"])
        destinations = sorted(c for c in pg_index.get(key, set()) if c != origin)
        if len(destinations) != 1:
            continue
        dest = destinations[0]
        targets[key] = cohort_label(dest)
        transfer_in[dest].add(key)
    return targets, transfer_in


def collect_review_links(gs_client, pg_index, birth_map=None):
    """모든 과정·기수의 2.3 사업팀 시트에서 이관 건을 모아 도착 과정을 연결합니다.

    2.3 나이가 내부 DB 생년월일과 맞지 않는 건(동명이인 의심)은 연결하지 않고 목록으로 돌려줍니다.
    시트 읽기에 실패한 기수는 건너뜁니다 (이 실패는 아래 2.2 반영 단계에서 확인 목록에 남습니다).

    Args:
        gs_client: gspread 클라이언트
        pg_index: build_transfer_links에 넘길 PG 신청 과정 색인
        birth_map: fetch_birth_map 결과 (None이면 나이 검사를 하지 않음)

    Returns:
        (targets, transfer_in, mismatches): build_transfer_links 결과와,
        mismatches는 [(과정ID, 기수, 이름, 신청일, 2.3 나이, DB 생년월일 목록)] 목록
    """
    origin_transfers = []
    mismatches = []
    for course_id, course in COURSES.items():
        for semester, cohort in sorted(course.get("cohorts", {}).items()):
            if not registry.is_active(course_id, semester):
                continue  # 비활성 기수 시트는 읽지 않습니다
            try:
                items = read_review_items(gs_client, cohort)
            except Exception:
                logger.warning("[%s %s기] 2.3 이관 도착 과정 확인을 건너뜁니다", course_id, semester)
                continue
            age_mismatch = find_age_mismatches(items, birth_map or {})
            for (name, date), (sheet_age, births) in age_mismatch.items():
                mismatches.append((course_id, semester, name, date, sheet_age, births))
            for item in items:
                if (item["name"], item["apply_date"]) in age_mismatch:
                    continue
                if is_manual_hold(course_id, item["name"], item["apply_date"]):
                    continue
                origin_transfers.append(((course_id, semester), item))
    targets, transfer_in = build_transfer_links(origin_transfers, pg_index)
    return targets, transfer_in, mismatches


def age_mismatch_note(course_id, semester, name, date, sheet_age, births):
    """나이 불일치 건의 확인 목록 문구를 만듭니다.

    Args:
        course_id: 과정 ID
        semester: 기수
        name: 신청자 이름
        date: 신청일 (datetime.date)
        sheet_age: 2.3 나이
        births: 내부 DB 생년월일 문자열 목록

    Returns:
        확인 목록에 넣을 문구
    """
    return (f"[2.3 나이 불일치] {course_id} {semester}기 {date} {name}: 2.3 나이 {sheet_age}세, "
            f"내부 DB 생년월일 {', '.join(births)} - 동명이인 가능성이 있어 이관 반영을 보류합니다 (사업팀 확인 필요)")


# 과정ID → PG 과정 코드 역매핑 (이관 출발 과정의 GA 조회에 사용)
COURSE_CODE_BY_ID = {}
for _code, _course_id in COURSE_MAPPING.items():
    COURSE_CODE_BY_ID.setdefault(_course_id, _code)  # 같은 과정에 코드가 여럿이면 먼저 적힌 코드(현행 코드)를 씀


def fetch_origin_match(bq_client, name, apply_date, origin_code):
    """이관 나간 과정(출발 과정)에서 한 신청의 GA 유입 정보를 찾습니다.

    sql/ga_transfer_origin_match.sql을 씁니다. uuid 또는 신청 시각 ±10분으로 출발 과정 페이지의 Apply_step2 이벤트와 맞춥니다.

    Args:
        bq_client: bigquery.Client 객체
        name: 신청자 이름
        apply_date: 신청일 (datetime.date)
        origin_code: 출발 과정 PG 코드 (예: 'AI-AGENT')

    Returns:
        build_updates에 넘길 매칭 결과 dict, 찾지 못하면 None
    """
    sql = ORIGIN_MATCH_SQL_PATH.read_text(encoding="utf-8")
    job_config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("target_date", "DATE", apply_date),
        bigquery.ScalarQueryParameter("name", "STRING", name),
        bigquery.ScalarQueryParameter("course_code", "STRING", origin_code),
    ])
    rows = [dict(row.items()) for row in bq_client.query(sql, job_config=job_config).result()]
    if not rows:
        return None
    match = rows[0]
    match.update({"name": name, "db_submitted_at": apply_date.isoformat(), "applicant_birth": None, "_ga_ready": True})
    return match


def read_review_items(gs_client, cohort):
    """2.3 사업팀 시트의 이관 건 목록(신청 시각·나이 포함)을 읽습니다.

    Args:
        gs_client: gspread 클라이언트
        cohort: 과정·기수 설정 dict (sheet_id 포함)

    Returns:
        scan_review_transfers 결과 목록
    """
    review_values = read_sheet_values_with_retry(gs_client, cohort, sheet_name=REVIEW_TAB)
    return scan_review_transfers(review_values)


def fetch_origin_match_by_time(bq_client, name, applied_at, origin_code):
    """내부 DB에 신청 기록이 없는 2.3 이관 건을 신청 시각(±10분)으로 출발 과정 GA 기록에 맞춥니다.

    sql/ga_transfer_origin_by_time.sql을 씁니다. 후보 사용자가 한 명일 때만 채택하고,
    여러 명이거나 없으면 자동으로 정하지 않습니다 (잘못된 유입 채널 기록 방지).

    Args:
        bq_client: bigquery.Client 객체
        name: 신청자 이름
        applied_at: 2.3 신청 시각 (KST tzinfo 포함 datetime)
        origin_code: 출발 과정 PG 코드 (예: 'EDATA')

    Returns:
        (match, reason): match는 build_updates에 넘길 dict(없으면 None), reason은 실패 사유 문구(성공 시 빈 문자열)
    """
    sql = ORIGIN_TIME_MATCH_SQL_PATH.read_text(encoding="utf-8")
    applied_utc = applied_at.astimezone(dt.timezone.utc)
    job_config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("target_date", "DATE", applied_at.date()),
        bigquery.ScalarQueryParameter("origin_ts", "TIMESTAMP", applied_utc),
        bigquery.ScalarQueryParameter("course_code", "STRING", origin_code),
    ])
    rows = [dict(row.items()) for row in bq_client.query(sql, job_config=job_config).result()]
    if not rows:
        return None, "출발 과정 GA 기록을 찾지 못함 (신청 시각 ±10분 내 이벤트 없음)"
    if len(rows) > 1:
        return None, f"신청 시각 ±10분 내 GA 사용자 {len(rows)}명으로 특정 불가"
    match = rows[0]
    match.update({"name": name, "db_submitted_at": applied_at.date().isoformat(),
                  "applicant_birth": None, "_ga_ready": True})
    return match, ""


def fill_transfer_channels(bq_client, gs_client, apply, birth_map=None):
    """사유가 '이관'인데 유입 채널이 빈 2.2 행에, 출발 과정의 GA 유입 경로를 채웁니다.

    2.3 사업팀 이관으로 새로 추가된 행처럼 유입 정보가 비어 있는 건이 대상입니다.
    사람이 입력한 채널은 덮어쓰지 않습니다 (build_updates의 기존 보호 로직 사용).
    2.3 나이가 DB 생년월일과 다른 동명이인 의심 건은 채우지 않습니다.

    Args:
        bq_client: bigquery.Client 객체
        gs_client: gspread 클라이언트
        apply: True면 시트에 기록, False면 드라이런
        birth_map: fetch_birth_map 결과 (None이면 나이 검사를 하지 않음)

    Returns:
        확인이 필요한 항목 문구 목록 (유입 경로를 찾지 못한 건)
    """
    notes = []
    for course_id, course in COURSES.items():
        origin_code = COURSE_CODE_BY_ID.get(course_id)
        if origin_code is None:
            continue
        for semester, cohort in sorted(course.get("cohorts", {}).items()):
            label = f"{course_id} {semester}기"
            if not registry.step_enabled(course_id, semester, "sheet_sync"):
                continue  # 활성 아니거나 시트 기록이 꺼진 기수는 읽지도 쓰지도 않습니다
            try:
                values = read_sheet_values_with_retry(gs_client, cohort)
                header_row = find_header_row(values, cohort["header_row"])
                headers = [h.strip() for h in values[header_row - 1]]
                if "사유" not in headers or "유입 채널" not in headers:
                    continue
                reason_col, channel_col = headers.index("사유"), headers.index("유입 채널")
                name_col, date_col = headers.index("신청자 이름"), headers.index("일자")
                targets = []
                for row in values[header_row:]:
                    name = cell(row, name_col)
                    date = parse_date(cell(row, date_col))
                    if name and date and cell(row, reason_col) == TRANSFER_REASON and not cell(row, channel_col):
                        targets.append((name, date))
            except Exception:
                logger.exception("[%s] 이관 유입 경로 확인 중 시트 읽기 실패", label)
                notes.append(f"[유입 경로 확인 실패] {label}: 시트 읽기 실패로 이관 유입 경로를 확인하지 못했습니다")
                continue

            matches = []
            review_items = None  # 2.3 이관 건 목록. 나이 검사와 시각 기준 매칭에 필요할 때 기수당 한 번만 읽음
            review_times, age_mismatch = {}, {}
            for name, date in targets:
                if is_test_applicant(name):
                    continue
                if review_items is None:
                    try:
                        review_items = read_review_items(gs_client, cohort)
                    except Exception:
                        logger.exception("[%s] 2.3 이관 건 읽기 실패", label)
                        review_items = []
                        notes.append(f"[유입 경로 확인 실패] {label}: 2.3 시트 읽기 실패로 나이 검사와 시각 기준 매칭을 건너뜁니다")
                    review_times = {(i["name"], i["apply_date"]): i["applied_at"] for i in review_items if i["applied_at"]}
                    age_mismatch = find_age_mismatches(review_items, birth_map or {})
                if (name, date) in age_mismatch:
                    # 2.3 나이가 DB 생년월일과 다르면 동명이인이므로 GA 기록을 붙이지 않음
                    sheet_age, births = age_mismatch[(name, date)]
                    notes.append(age_mismatch_note(course_id, semester, name, date, sheet_age, births)
                                 + " (유입 채널 기록 보류)")
                    continue
                match = fetch_origin_match(bq_client, name, date, origin_code)
                reason = "출발 과정 GA 기록을 찾지 못함"
                if match is None:
                    # 내부 DB에 신청 기록이 없는 2.3 전용 이관 건은 2.3 신청 시각으로 GA 사용자를 찾음
                    applied_at = review_times.get((name, date))
                    if applied_at is None:
                        reason = "출발 과정 GA 기록을 찾지 못함 (2.3 신청 시각 없음)"
                    else:
                        match, reason = fetch_origin_match_by_time(bq_client, name, applied_at, origin_code)
                if match is None:
                    notes.append(f"[유입 경로 확인 필요] {label} {date} {name}: {reason} (유입 채널 직접 입력 필요)")
                    continue
                matches.append(match)
            if not matches:
                continue

            skip_fields = EMPLOYED_SKIP_FIELDS if COURSES[course_id]["type"] == "employed" else frozenset()
            updates, _skipped, written, _fmt, _added, _transferred = build_updates(
                values, cohort["header_row"], matches, skip_fields, None, course_id)
            logger.info("[%s] 이관 유입 경로 %d건 확인, 기록 대상 셀 %d개", label, len(matches), len(updates))
            for update in updates:
                logger.info("  %s → %s", update["range"], update["values"][0][0])
            if apply and updates:
                try:
                    worksheet = open_worksheet_with_retry(gs_client, cohort)
                    worksheet.batch_update(updates, value_input_option="RAW")
                    append_auto_log(bq_client, course_id, semester, written)
                    logger.info("[%s] 이관 유입 경로 기록 완료", label)
                except Exception:
                    logger.exception("[%s] 이관 유입 경로 기록 실패", label)
                    notes.append(f"[기록 실패] {label}: 이관 유입 경로 기록에 실패했습니다 (로그 확인 후 재실행 필요)")
    return notes


def main():
    """CLI 진입점: 기본 정보는 바로, 유입 정보는 GA가 준비된 날짜만 과정별 시트에 기록합니다."""
    parser = argparse.ArgumentParser(description="BigQuery 매칭 결과를 과정별 시트에 기록")
    parser.add_argument("--start", type=parse_cli_date, help="시작일 YYYY-MM-DD (기본: 반영 시작일 2026-10-28)")
    parser.add_argument("--end", type=parse_cli_date, help="종료일 YYYY-MM-DD (기본: 어제 KST)")
    parser.add_argument("--apply", action="store_true", help="실제로 시트에 기록 (없으면 드라이런)")
    parser.add_argument("--only-names", default="", help="이 이름들만 반영 (쉼표로 구분, 수동 보정용)")
    parser.add_argument("--fill-transfer-channels", action="store_true",
                        help="이관 누락 인원의 유입 경로만 채우고 종료 (다른 시트 기록은 하지 않음)")
    args = parser.parse_args()

    yesterday = dt.datetime.now(KST).date() - dt.timedelta(days=1)
    if args.start:
        start, end = args.start, args.end or args.start
    else:
        # 기본은 반영 시작일부터 어제까지 전체를 다시 확인합니다.
        # 이전에 기록된 신청자도 DB와 대조해 추가(다른 과정 이관 입과 등)·이관 표시를 맞추기 위함입니다.
        start, end = APPLY_START_DATE, args.end or yesterday
    mode = "APPLY" if args.apply else "DRY-RUN"
    logger.info("실행 모드: %s, 기간: %s ~ %s", mode, start, end)

    # 이전 실행의 확인 목록이 남아 메일에 잘못 실리지 않도록 먼저 삭제 (실행이 중단되면 파일이 없어 메일에서 알 수 있음)
    HUMAN_CHECK_PATH.unlink(missing_ok=True)

    bq_client = bigquery.Client(project=BQ_PROJECT, credentials=get_credentials(BQ_SCOPES))
    gs_client = gspread.authorize(get_credentials(SHEETS_SCOPES))
    # 운영 설정(활성·작업 체크)을 먼저 반영해 활성 기수만 처리합니다. 설정을 못 읽으면 전체 기수를 돌리지 않고 멈춥니다.
    registry.apply_registry(COURSES, RECRUITING_COHORTS, registry.read_entries_or_raise(bq_client))
    ensure_log_table(bq_client)

    if args.fill_transfer_channels:
        # 유입 경로만 채우는 단독 실행 (명단 기록·이관 표시는 하지 않음)
        notes = fill_transfer_channels(bq_client, gs_client, args.apply, fetch_birth_map(bq_client))
        logger.info("이관 유입 경로 확인 완료 (확인 필요 %d건)", len(notes))
        for note in notes:
            logger.warning(note)
        return

    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    ready = {day: ga_ready(bq_client, day) for day in days}
    auto_log = fetch_auto_log(bq_client)
    grouped = group_by_cohort(bq_client, start, end, ready)

    # 명단 기준은 PG다. BigQuery 적재는 신규 신청만 추가하므로 과정 변경이 반영되지 않는다.
    # BigQuery 매칭 결과는 GA 유입 정보를 붙이는 데만 쓴다 (이름·신청일·과정·기수 기준).
    # 같은 사람이 같은 날 여러 과정에 지원하면 과정별로 따로 매칭해야 한쪽 GA 정보가 덮어써지지 않는다.
    ga_by_key = {}
    for (course_id, semester), rows in grouped.items():
        for row in rows:
            ga_by_key[(row["name"].strip(), parse_date(row["db_submitted_at"]), course_id, semester)] = row

    all_pg = fetch_pg_applicants()
    # 이름·신청일별 PG상 현재 과정 색인 (2.3 이관의 도착 과정 판단용, 명단 기간과 무관하게 전체 사용)
    pg_index = defaultdict(set)
    for person in all_pg:
        course_id = COURSE_MAPPING.get(person["course"])
        if course_id is None or is_test_applicant(person["name"]):
            continue
        pg_index[(person["name"].strip(), person["date"])].add((course_id, int(person["semester"])))

    pg_by_cohort = defaultdict(list)
    for person in all_pg:
        if not (start <= person["date"] <= end) or person["date"] < APPLY_START_DATE:
            continue
        if is_test_applicant(person["name"]):
            continue
        course_id = COURSE_MAPPING.get(person["course"])
        if course_id is None:
            continue
        pg_by_cohort[(course_id, int(person["semester"]))].append(person)

    only_names = {name.strip() for name in args.only_names.split(",") if name.strip()} if args.only_names else None
    human_check = []

    # 2.3 이관 건의 도착 과정을 먼저 정함: 도착 과정 채널('타 과정에서 이관')과 이관 나간 행의 과정 칸에 씀
    # 2.3 나이와 DB 생년월일 대조 (동명이인을 같은 사람으로 묶지 않도록 이관 반영을 보류)
    birth_map = fetch_birth_map(bq_client)
    transfer_targets, transfer_in_by_cohort, age_mismatches = collect_review_links(gs_client, pg_index, birth_map)
    mismatch_keys = {(c, sem, name, date) for c, sem, name, date, _age, _births in age_mismatches}
    for course_id_m, semester_m, name_m, date_m, sheet_age, births in age_mismatches:
        human_check.append(age_mismatch_note(course_id_m, semester_m, name_m, date_m, sheet_age, births))

    for (course_id, semester), people in sorted(pg_by_cohort.items()):
        cohort = COURSES.get(course_id, {}).get("cohorts", {}).get(semester)
        if cohort is None:
            logger.warning("config에 없는 기수: %s %s기 (%d건)", course_id, semester, len(people))
            continue
        label = f"{course_id} {semester}기"
        if not registry.step_enabled(course_id, semester, "sheet_sync"):
            logger.info("[%s] 비활성 또는 시트 기록 꺼짐: 건너뜀", label)
            continue

        # 테스트 번호 신청은 기록하지 않되, 시트 행을 '이관'으로 잘못 표시하지 않도록 DB 키에는 남김
        test_keys = {(p["name"].strip(), p["date"]) for p in people if p["is_test_phone"]}
        people = [p for p in people if not p["is_test_phone"]]
        # 자동 반영 보류 건은 PG에 있어도 기록하지 않음. 명단에서 빠진 것으로 보고 '이관' 표시하지 않도록 DB 키에 남김
        hold_keys = {(name, date) for (hold_course, name, date) in MANUAL_HOLD_APPLICANTS if hold_course == course_id}
        people = [p for p in people if (p["name"].strip(), p["date"]) not in hold_keys]
        rows = []
        for person in people:
            name = person["name"].strip()
            key = (name, person["date"], course_id, semester)
            if key in ga_by_key:
                rows.append(dict(ga_by_key[key]))
            else:
                # BigQuery에 없는 신청자는 GA 정보 없이 기본 정보(일자·이름·연령대)만 기록
                rows.append({
                    "name": name, "db_submitted_at": person["date"].isoformat(),
                    "applicant_birth": person["applicant_birth"], "_ga_ready": False,
                    "session_source": "", "session_medium": "", "session_campaign": "",
                    "session_content": "", "session_term": "",
                })
            if needs_birth_check(course_id, semester, name, person["applicant_birth"]):
                human_check.append(f"[생년월일 없음] {label} {person['date']} {name}: 연령대 공란 (PG 생년월일 입력 필요)")
        db_keys = {(row["name"].strip(), parse_date(row["db_submitted_at"])) for row in rows} | test_keys | hold_keys

        try:
            worksheet = open_worksheet_with_retry(gs_client, cohort)
            is_employed = COURSES[course_id]["type"] == "employed"
            skip_fields = EMPLOYED_SKIP_FIELDS if is_employed else frozenset()
            updates, skipped, written, format_src, appended_rows, transferred = build_updates(
                worksheet.get_all_values(), cohort["header_row"], rows, skip_fields, auto_log, course_id,
                db_keys=db_keys, check_start=max(start, APPLY_START_DATE), check_end=end, only_names=only_names,
                transfer_in=frozenset(transfer_in_by_cohort.get((course_id, semester), set())),
                transfer_targets=transfer_targets,
            )
        except Exception:
            # 한 시트의 문제가 다른 과정/기수 처리를 막지 않도록 건너뜀
            logger.exception("[%s] 시트 처리 실패, 다음 기수로 넘어감", label)
            continue

        for reason in skipped:
            logger.warning("[%s] 건너뜀 - %s", label, reason)
            if "DB에 없음" in reason:
                human_check.append(f"[사유 충돌] {label} {reason} (이관 표시 안 함 - 확인 필요)")
        for item in transferred:
            human_check.append(f"[이관 표시] {label} {item['row']}행 {item['apply_date']} {item['name']}: 사유 '{TRANSFER_REASON}' 기록 (확인 권장)")

        logger.info("[%s] PG 명단 %d건, 기록 대상 셀 %d개, 이관 표시 %d건",
                    label, len(rows), len(updates), len(transferred))
        for update in updates:
            logger.info("  %s → %s", update["range"], update["values"][0][0])

        if args.apply and updates:
            try:
                worksheet.batch_update(updates, value_input_option="RAW")
            except Exception:
                # 한 기수의 기록 실패가 다른 과정 처리와 이관 인원 확인을 막지 않도록 건너뜀
                logger.exception("[%s] 시트 값 기록 실패, 다음 기수로 넘어감", label)
                human_check.append(f"[기록 실패] {label}: 시트 값 기록에 실패했습니다 (로그 확인 후 재실행 필요)")
                continue
            try:
                copy_row_formats(worksheet, format_src, appended_rows)
            except Exception:
                # 서식 복사 실패(예: 필터로 숨겨진 행 포함)는 이미 기록된 값을 되돌리지 않고 메일 확인 목록에 남김
                logger.exception("[%s] 서식 복사 실패 (값 기록은 유지됨)", label)
                human_check.append(f"[서식 복사 실패] {label}: 값은 기록됨, 신규 행 서식·드롭다운 수동 확인 필요 (필터 상태 확인)")
            logger.info("[%s] 시트 기록 완료", label)
            try:
                append_auto_log(bq_client, course_id, semester, written)
            except Exception:
                # 시트 기록은 끝났으므로 로그 적재 실패만 확인 목록에 남김
                logger.exception("[%s] 자동 로그 적재 실패", label)
                human_check.append(f"[로그 적재 실패] {label}: 시트 기록은 완료, BigQuery 자동 로그 적재 실패 (확인 필요)")

    # 이관 인원 확인: 명단 기간과 무관하게 모든 과정·기수 시트를 훑어 매일 메일에 포함
    for course_id, course in COURSES.items():
        for semester, cohort in sorted(course.get("cohorts", {}).items()):
            if not registry.step_enabled(course_id, semester, "sheet_sync"):
                continue
            label = f"{course_id} {semester}기"
            if not registry.is_active(course_id, semester):
                continue  # 활성 기수만 이관 인원을 확인합니다
            sheet_write_on = registry.step_enabled(course_id, semester, "sheet_sync")
            try:
                values = read_sheet_values_with_retry(gs_client, cohort)
            except Exception:
                logger.exception("[%s] 이관 인원 확인 중 시트 읽기 실패", label)
                # 확인하지 못한 과정은 메일에 그대로 드러나야 누락을 알 수 있다
                human_check.append(f"[이관 확인 실패] {label}: 시트 읽기 실패로 이관 인원을 확인하지 못했습니다")
                continue
            for item in find_transfer_candidates(values, cohort["header_row"]):
                human_check.append(
                    f"[이관 인원] {label} {item['row']}행 {item['apply_date']} {item['name']}: "
                    f"사유 '{TRANSFER_REASON}', 이관 과정 미기재 - 시트 '{TRANSFER_COURSE_HEADERS[0]}' 열 확인·기록 필요"
                )

            # 사업팀 검토 시트(2.3)의 이관을 2.2 사유 칸에 반영 (명단 기간과 무관하게 전체 대상)
            try:
                review_values = read_sheet_values_with_retry(gs_client, cohort, sheet_name=REVIEW_TAB)
            except gspread.exceptions.WorksheetNotFound:
                logger.warning("[%s] '%s' 탭이 없어 사업팀 이관 반영을 건너뜁니다", label, REVIEW_TAB)
                continue
            except Exception:
                logger.exception("[%s] 사업팀 시트 읽기 실패", label)
                human_check.append(f"[이관 반영 확인 실패] {label}: 사업팀 시트 읽기 실패로 2.2 사유 반영을 확인하지 못했습니다")
                continue
            # 자동 반영 보류 건은 2.3 이관이 있어도 2.2 사유 칸을 바꾸지 않음
            review_transfers = [t for t in find_review_transfers(review_values)
                                if not is_manual_hold(course_id, t["name"], t["apply_date"])
                                and (course_id, semester, t["name"], t["apply_date"]) not in mismatch_keys]
            updates, notes, marked, format_src, appended_rows = build_review_transfer_updates(
                values, cohort["header_row"], review_transfers, only_names, transfer_targets, label=label)
            human_check.extend(notes)
            if args.apply and updates and sheet_write_on:
                try:
                    worksheet = open_worksheet_with_retry(gs_client, cohort)
                    worksheet.batch_update(updates, value_input_option="RAW")
                except Exception:
                    logger.exception("[%s] 사업팀 이관 반영 기록 실패", label)
                    human_check.append(f"[기록 실패] {label}: 사업팀 이관 반영 기록에 실패했습니다 (로그 확인 후 재실행 필요)")
                    continue
                if appended_rows:
                    try:
                        copy_row_formats(worksheet, format_src, appended_rows)
                    except Exception:
                        logger.exception("[%s] 이관 추가 행 서식 복사 실패", label)
                        human_check.append(f"[서식 복사 실패] {label}: 이관 추가 행의 서식·드롭다운 수동 확인 필요 (값은 기록됨)")
            for item in marked:
                state = "기록" if (args.apply and sheet_write_on) else "기록 예정(드라이런)"
                if item["appended"]:
                    human_check.append(
                        f"[이관 행 추가] {label} {item['row']}행 {item['apply_date']} {item['name']}: "
                        f"2.2에 없던 2.3 이관 건을 행으로 {state} (유입 정보·연령대 미기재 - 필요 시 보정)"
                    )
                    continue
                human_check.append(
                    f"[이관 반영] {label} {item['row']}행 {item['apply_date']} {item['name']}: "
                    f"사업팀 시트 이관을 2.2 사유 '{TRANSFER_REASON}'로 {state}, "
                    f"시트 '{TRANSFER_COURSE_HEADERS[0]}' 열 이관 과정 기록 필요"
                )
            if marked:
                logger.info("[%s] 사업팀 이관 %d건 처리 (행 추가 %d건) %s",
                            label, len(marked), len(appended_rows), "기록" if args.apply else "기록 예정")

    # 이관 누락 인원의 유입 경로 보정 (출발 과정 GA 기록으로 채움, 찾지 못한 건은 확인 목록에 남김)
    human_check.extend(fill_transfer_channels(bq_client, gs_client, args.apply, birth_map))

    # 모집 마감 후 1개월 이상 지난 과정·기수는 메일의 확인 목록에서 뺍니다
    recruit_ends = fetch_recruit_end_dates(bq_client)
    today = dt.datetime.now(KST).date()
    kept = drop_closed_cohort_notes(human_check, recruit_ends, today)
    if len(kept) != len(human_check):
        logger.info("모집 마감 %d개월 이상 경과 과정의 확인 항목 %d건 제외", RECRUIT_CLOSED_MONTHS, len(human_check) - len(kept))
    human_check = kept

    # 같은 확인 문구가 여러 단계에서 나오면 한 번만 남김
    human_check = list(dict.fromkeys(human_check))
    HUMAN_CHECK_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(human_check) if human_check else "확인 필요 항목 없음"
    HUMAN_CHECK_PATH.write_text(text + "\n", encoding="utf-8")
    logger.info("사람 확인 항목 %d건 → %s", len(human_check), HUMAN_CHECK_PATH)


if __name__ == "__main__":
    main()
