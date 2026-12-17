"""운영 설정 레지스트리: 기수 등록과 기수별 작업(활성·DB 추출·2.2 기록·2.1 업데이트) 설정을 Google 시트에서 읽고 씁니다.

시트가 설정되지 않았거나 읽지 못하면 src/config.py의 정적 설정을 그대로 씁니다 (모든 기수 활성, 모든 작업 실행).
"""

import datetime as dt
import logging
import re

from google.cloud import bigquery

logger = logging.getLogger(__name__)

# 운영 설정 저장 테이블 (대시보드에서 저장하고, 배치 스크립트도 같은 테이블을 읽습니다)
REGISTRY_TABLE_ID = "modulabs-ga-workspace.Modulabs_internal_DB.ops_cohort_registry"

# 기수별 작업 단계. db_extract: PG→BigQuery 추출, sheet_sync: 2.2·2.3 시트 기록, ad_update: 2.1 유입현황 업데이트
STEPS = ("db_extract", "sheet_sync", "ad_update")
COLUMNS = ["course_id", "course_name", "course_type", "cohort", "sheet_id", "sheet_name", "header_row",
           "active", "db_extract", "sheet_sync", "ad_update", "recruiting", "updated_at"]
DEFAULT_SHEET_NAME = "2.2 일자별 신청현황"
DEFAULT_HEADER_ROW = 4

# (과정ID, 기수) -> {"active", "db_extract", "sheet_sync", "ad_update", "recruiting"} 상태
_state = {}


def parse_sheet_id(text):
    """구글 시트 URL 또는 ID 문자열에서 스프레드시트 ID를 꺼냅니다.

    Args:
        text: 시트 URL 또는 ID

    Returns:
        스프레드시트 ID 문자열 (없으면 빈 문자열)
    """
    raw = str(text or "").strip()
    match = re.search(r"/d/([A-Za-z0-9_-]+)", raw)
    if match:
        return match.group(1)
    return raw if re.fullmatch(r"[A-Za-z0-9_-]{20,}", raw) else ""


def to_bool(value, default=True):
    """시트 셀 값(TRUE/FALSE, 체크박스, 문자열)을 bool로 바꿉니다.

    Args:
        value: 셀 값
        default: 빈 값일 때 쓸 기본값

    Returns:
        bool 값
    """
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in ("", "none"):
        return default
    return text in ("true", "t", "1", "y", "yes", "o", "예", "체크", "활성")


def to_int(value, default=None):
    """셀 값을 정수로 바꿉니다. 변환할 수 없으면 기본값을 돌려줍니다."""
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def values_to_entries(values):
    """시트의 2차원 값 목록(헤더 포함)을 기수 항목 목록으로 바꿉니다.

    Args:
        values: get_all_values() 결과

    Returns:
        항목 dict 목록 (course_id와 cohort가 정수로 해석되는 행만 포함)
    """
    if not values:
        return []
    header = [str(h).strip() for h in values[0]]
    entries = []
    for row in values[1:]:
        item = {name: (row[idx] if idx < len(row) else "") for idx, name in enumerate(header) if name}
        course_id = str(item.get("course_id", "")).strip()
        cohort = to_int(item.get("cohort"))
        if not course_id or cohort is None:
            continue
        entries.append({
            "course_id": course_id,
            "course_name": str(item.get("course_name", "")).strip(),
            "course_type": str(item.get("course_type", "")).strip() or "unemployed",
            "cohort": cohort,
            "sheet_id": parse_sheet_id(item.get("sheet_id", "")),
            "sheet_name": str(item.get("sheet_name", "")).strip() or DEFAULT_SHEET_NAME,
            "header_row": to_int(item.get("header_row"), DEFAULT_HEADER_ROW),
            "active": to_bool(item.get("active"), True),
            "db_extract": to_bool(item.get("db_extract"), True),
            "sheet_sync": to_bool(item.get("sheet_sync"), True),
            "ad_update": to_bool(item.get("ad_update"), True),
            "recruiting": to_bool(item.get("recruiting"), False),
            "updated_at": str(item.get("updated_at", "")).strip(),
        })
    return entries


def seed_entries(courses, recruiting):
    """정적 설정(config)을 시트에 처음 채울 항목으로 바꿉니다. 모집 중인 기수만 활성으로 둡니다.

    Args:
        courses: config.COURSES
        recruiting: config.RECRUITING_COHORTS

    Returns:
        기수 항목 dict 목록
    """
    recruiting_set = set(recruiting)
    entries = []
    for course_id, course in courses.items():
        for semester, cohort in sorted(course.get("cohorts", {}).items()):
            active = (course_id, semester) in recruiting_set
            entries.append({
                "course_id": course_id, "course_name": course.get("name", ""),
                "course_type": course.get("type", "unemployed"), "cohort": semester,
                "sheet_id": cohort.get("sheet_id", ""), "sheet_name": cohort.get("sheet_name", DEFAULT_SHEET_NAME),
                "header_row": cohort.get("header_row", DEFAULT_HEADER_ROW),
                "active": active, "db_extract": True, "sheet_sync": True, "ad_update": True,
                "recruiting": active, "updated_at": "",
            })
    return entries


def apply_registry(courses, recruiting, entries):
    """시트 항목을 config의 COURSES·RECRUITING_COHORTS에 반영하고 기수별 작업 상태를 저장합니다.

    새 과정·기수는 COURSES에 추가하고, 기존 항목의 시트 정보는 시트 값으로 바꿉니다.
    RECRUITING_COHORTS는 제자리에서 갱신합니다 (다른 모듈이 같은 객체를 import하고 있기 때문).

    Args:
        courses: config.COURSES (제자리 갱신)
        recruiting: config.RECRUITING_COHORTS (제자리 갱신)
        entries: values_to_entries 결과
    """
    if not entries:
        # 빈 목록은 '설정 없음'과 구별할 수 없으므로 정적 설정을 그대로 둡니다 (실수로 전체가 빠지는 것을 막음)
        return
    _state.clear()
    seen = {(e["course_id"], e["cohort"]) for e in entries}
    # 설정 테이블에서 삭제된 기수는 과정 목록에서도 뺍니다
    for course_id, course in courses.items():
        for semester in list(course.get("cohorts", {})):
            if (course_id, semester) not in seen:
                del course["cohorts"][semester]
    for e in entries:
        course = courses.get(e["course_id"])
        if course is None:
            if not e["course_name"]:
                logger.warning("등록되지 않은 과정 ID(과정명 없음)라 건너뜁니다: %s", e["course_id"])
                continue
            course = courses[e["course_id"]] = {"name": e["course_name"], "type": e["course_type"], "cohorts": {}}
        if e["sheet_id"]:
            # 시트 ID를 비운 행은 기존 기수 설정을 그대로 둡니다
            course["cohorts"][e["cohort"]] = {
                "sheet_id": e["sheet_id"], "sheet_name": e["sheet_name"], "header_row": e["header_row"],
            }
        _state[(e["course_id"], e["cohort"])] = {key: e[key] for key in ("active", "recruiting", *STEPS)}

    recruiting[:] = [(e["course_id"], e["cohort"]) for e in entries if e["recruiting"] and e["active"]]


def is_active(course_id, semester):
    """기수가 활성인지 확인합니다. 시트에 없는 기수는 활성으로 봅니다.

    Args:
        course_id: 과정 ID
        semester: 기수 번호

    Returns:
        활성 여부
    """
    return _state.get((course_id, semester), {}).get("active", True)


def step_enabled(course_id, semester, step):
    """기수의 작업 단계가 켜져 있는지 확인합니다. 활성이 아니면 항상 False입니다.

    Args:
        course_id: 과정 ID
        semester: 기수 번호
        step: STEPS 중 하나

    Returns:
        실행 여부
    """
    if not is_active(course_id, semester):
        return False
    return _state.get((course_id, semester), {}).get(step, True)


def course_step_enabled(course_id, step):
    """과정 단위 작업(PG 추출 등)을 돌릴지 정합니다. 그 과정 기수 중 하나라도 해당 단계가 켜져 있으면 True.

    시트에 기수가 하나도 없는 과정은 설정 대상이 아니므로 True입니다.

    Args:
        course_id: 과정 ID
        step: STEPS 중 하나

    Returns:
        실행 여부
    """
    keys = [key for key in _state if key[0] == course_id]
    if not keys:
        return True
    return any(step_enabled(cid, sem, step) for cid, sem in keys)


SCHEMA = [
    bigquery.SchemaField("course_id", "STRING"),
    bigquery.SchemaField("course_name", "STRING"),
    bigquery.SchemaField("course_type", "STRING"),
    bigquery.SchemaField("cohort", "INTEGER"),
    bigquery.SchemaField("sheet_id", "STRING"),
    bigquery.SchemaField("sheet_name", "STRING"),
    bigquery.SchemaField("header_row", "INTEGER"),
    bigquery.SchemaField("active", "BOOLEAN"),
    bigquery.SchemaField("db_extract", "BOOLEAN"),
    bigquery.SchemaField("sheet_sync", "BOOLEAN"),
    bigquery.SchemaField("ad_update", "BOOLEAN"),
    bigquery.SchemaField("recruiting", "BOOLEAN"),
    bigquery.SchemaField("updated_at", "STRING"),
]


def read_entries(bq_client, table_id=None):
    """운영 설정 테이블을 읽어 항목 목록을 돌려줍니다.

    Args:
        bq_client: bigquery.Client 객체
        table_id: 테이블 ID (기본값: REGISTRY_TABLE_ID)

    Returns:
        항목 목록 (테이블이 없거나 읽지 못하면 None)
    """
    table_id = table_id or REGISTRY_TABLE_ID
    try:
        rows = list(bq_client.query(f"SELECT * FROM `{table_id}`").result())
    except Exception as error:  # 테이블이 없거나 읽지 못하면 정적 설정으로 계속 동작합니다
        logger.error("운영 설정 테이블 읽기 실패: %s", error)
        return None
    values = [COLUMNS]
    for row in rows:
        values.append(["" if row.get(col) is None else str(row.get(col)) for col in COLUMNS])
    return values_to_entries(values)


def read_entries_or_raise(bq_client, table_id=None):
    """배치용: 운영 설정을 읽고, 못 읽거나 비어 있으면 예외를 냅니다.

    배치는 설정을 못 읽었을 때 정적 설정(전체 기수)으로 돌지 않고 멈춰야 합니다. 활성 기수만 처리하는 전제가 깨지기 때문입니다.

    Args:
        bq_client: bigquery.Client 객체
        table_id: 테이블 ID (기본값: REGISTRY_TABLE_ID)

    Returns:
        항목 목록 (비어 있지 않음)
    """
    entries = read_entries(bq_client, table_id)
    if not entries:
        raise RuntimeError("운영 설정을 읽지 못했거나 비어 있어 실행을 중단합니다 (전체 기수 실행 방지)")
    return entries


def write_entries(bq_client, entries, table_id=None):
    """항목 목록으로 운영 설정 테이블을 통째로 바꿉니다 (WRITE_TRUNCATE).

    Args:
        bq_client: bigquery.Client 객체 (쓰기 권한 필요)
        entries: 기수 항목 목록
        table_id: 테이블 ID (기본값: REGISTRY_TABLE_ID)
    """
    table_id = table_id or REGISTRY_TABLE_ID
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    records = [{
        "course_id": e["course_id"], "course_name": e["course_name"], "course_type": e["course_type"],
        "cohort": int(e["cohort"]), "sheet_id": e["sheet_id"], "sheet_name": e["sheet_name"],
        "header_row": int(e["header_row"] or DEFAULT_HEADER_ROW),
        "active": bool(e["active"]), "db_extract": bool(e["db_extract"]), "sheet_sync": bool(e["sheet_sync"]),
        "ad_update": bool(e["ad_update"]), "recruiting": bool(e["recruiting"]), "updated_at": now,
    } for e in entries]
    job = bq_client.load_table_from_json(
        records, table_id,
        job_config=bigquery.LoadJobConfig(schema=SCHEMA, write_disposition="WRITE_TRUNCATE"),
    )
    job.result()


def normalize_entries(entries):
    """저장 전 설정을 정리합니다. 비활성 기수의 작업 단계는 실제 설정값에서도 꺼 둡니다.

    Args:
        entries: 기수 항목 목록

    Returns:
        (정리된 항목 목록, 안내 문구 목록, 오류 문구 목록) 튜플
    """
    clean, notes, errors = [], [], []
    for e in entries:
        item = dict(e)
        label = f"{item['course_name'] or item['course_id']} {item['cohort']}기"
        if item["active"]:
            if not item["sheet_id"]:
                errors.append(f"{label}: 활성 기수는 시트 URL 또는 ID가 필요합니다")
        else:
            turned_off = [name for name in (*STEPS, "recruiting") if item.get(name)]
            if turned_off:
                notes.append(f"{label}: 비활성이라 {', '.join(turned_off)} 설정을 함께 껐습니다")
            for name in (*STEPS, "recruiting"):
                item[name] = False
        clean.append(item)
    return clean, notes, errors


def upsert_entry(entries, new_entry):
    """같은 (과정ID, 기수)가 있으면 바꾸고 없으면 추가한 새 목록을 돌려줍니다.

    Args:
        entries: 기존 항목 목록
        new_entry: 추가·수정할 항목

    Returns:
        새 항목 목록
    """
    key = (new_entry["course_id"], new_entry["cohort"])
    rest = [e for e in entries if (e["course_id"], e["cohort"]) != key]
    return rest + [new_entry]


def delete_entries(entries, keys):
    """(과정ID, 기수) 키 목록에 해당하는 항목을 뺀 새 목록을 돌려줍니다.

    Args:
        entries: 기존 항목 목록
        keys: 삭제할 (과정ID, 기수) 튜플 집합

    Returns:
        새 항목 목록
    """
    return [e for e in entries if (e["course_id"], e["cohort"]) not in keys]


def detect_sheet_layout(gs_client, sheet_id):
    """시트 URL/ID에서 2.2 탭 이름과 헤더 행 번호를 찾습니다.

    '2.2 일자별 신청현황' 탭을 우선 찾고, 없으면 이름에 '2.2'가 들어간 탭을 씁니다.
    헤더 행은 위쪽 12행 안에서 '신청자 이름' 또는 '유입 채널'이 있는 행입니다.

    Args:
        gs_client: gspread 클라이언트 (읽기 가능)
        sheet_id: 스프레드시트 ID 또는 URL

    Returns:
        {"ok": bool, "sheet_id", "sheet_name", "header_row", "message"} dict
    """
    sid = parse_sheet_id(sheet_id)
    if not sid:
        return {"ok": False, "sheet_id": "", "sheet_name": "", "header_row": None,
                "message": "시트 URL 또는 ID 형식이 아닙니다"}
    try:
        book = gs_client.open_by_key(sid)
    except Exception as error:
        return {"ok": False, "sheet_id": sid, "sheet_name": "", "header_row": None,
                "message": f"시트를 열 수 없습니다. 서비스 계정에 뷰어 이상으로 공유했는지 확인해주세요 ({error})"}
    titles = [ws.title for ws in book.worksheets()]
    tab = DEFAULT_SHEET_NAME if DEFAULT_SHEET_NAME in titles else next((t for t in titles if "2.2" in t), None)
    if tab is None:
        return {"ok": False, "sheet_id": sid, "sheet_name": "", "header_row": None,
                "message": f"'2.2' 탭을 찾지 못했습니다 (탭: {', '.join(titles[:8])})"}
    head = book.worksheet(tab).get("A1:Z12")
    for idx, row in enumerate(head, start=1):
        cells = {str(c).strip() for c in row}
        if "신청자 이름" in cells or "유입 채널" in cells:
            return {"ok": True, "sheet_id": sid, "sheet_name": tab, "header_row": idx,
                    "message": f"'{tab}' 탭, {idx}행이 헤더입니다"}
    return {"ok": False, "sheet_id": sid, "sheet_name": tab, "header_row": None,
            "message": f"'{tab}' 탭의 12행 안에서 헤더('신청자 이름' 또는 '유입 채널')를 찾지 못했습니다"}
