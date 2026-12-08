"""시트에 '직접 지원'으로 적힌 유입 채널을 GA 매칭 결과로 재검증해 잘못된 값을 고치는 스크립트.

흐름:
  1. 전 과정·기수 '2.2 일자별 신청현황' 시트에서 유입 채널이 '직접 지원'인 행을 찾음
  2. 같은 날짜의 GA 매칭 결과(sync_ga_channels.fetch_matched_rows)로 채널을 다시 분류
  3. GA에서 '직접 지원'이 아닌 구체적인 채널이 확인된 행만 수정
     (GA 매칭이 없거나 실제 직접 유입인 행은 그대로 둠)
  4. 수정 전 값을 logs/ 백업 JSON에 저장한 뒤 채널 칸만 갱신

기본값은 드라이런(시트 변경 없음)입니다. --apply 를 붙여야 실제로 기록합니다.
"""

import argparse
import datetime as dt
import json
import logging
import sys
from collections import defaultdict
from pathlib import Path

import gspread
from google.cloud import bigquery
from gspread.utils import rowcol_to_a1

# src 패키지와 같은 폴더의 sync_ga_channels 모듈을 import하기 위해 경로 추가
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import sync_ga_channels as sync  # noqa: E402
from src.config import COURSE_MAPPING, COURSES, DEFAULT_HEADER_ROW  # noqa: E402

# 재검증 대상 채널 값 (시트에 사람이 적은 값 포함)
TARGET_CHANNEL = "직접 지원"
# 백업 파일을 저장하는 폴더
BACKUP_DIR = PROJECT_ROOT / "logs"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("fix_direct_channel")


def reclassify(match, course_id):
    """GA 매칭 한 건으로 새 유입 채널을 정합니다. 직접 지원이면 그대로 두고, 판단 불가면 None.

    sync_ga_channels.build_updates와 같은 예외 규칙(모두연 홈페이지·X 유입·메타 광고 흔적)을 적용합니다.

    Args:
        match: BigQuery 매칭 결과 한 건
        course_id: 과정 ID (예: data_analysis)

    Returns:
        새 채널 이름. 구체적인 채널을 확인하지 못했으면 None
    """
    source = match["session_source"]
    medium = match["session_medium"]
    channel = sync.classify_channel(source, medium, match["session_campaign"])
    if (source, medium) == ("modulabs", "board_all") and COURSES[course_id]["type"] == "employed":
        channel = "모두연 홈페이지"
    if (source, medium) == ("twitter", "board_all") and course_id == "ai_data_intel":
        channel = "기타(유가)"
    if channel == TARGET_CHANNEL and sync.is_meta_ad(match):
        channel = "메타"
    if channel in (None, TARGET_CHANNEL):
        return None
    return channel


def load_ga_by_date(bq_client, days):
    """날짜별 GA 매칭 결과를 (이름, 신청일, 과정ID, 기수) 키의 dict로 모읍니다.

    GA 일별 테이블이 없는 날짜는 건너뜁니다.

    Args:
        bq_client: bigquery.Client 객체
        days: 조회할 날짜 목록 (datetime.date)

    Returns:
        {(이름, datetime.date, 과정ID, 기수): 매칭 결과 dict} dict
    """
    index = {}
    for day in days:
        if not sync.ga_ready(bq_client, day):
            logger.info("%s GA 일별 테이블 없음 - 건너뜀", day)
            continue
        for row in sync.fetch_matched_rows(bq_client, day):
            if sync.is_test_applicant(row["name"]):
                continue
            course_id = COURSE_MAPPING.get(row["course"])
            if course_id is None:
                continue
            key = (row["name"].strip(), sync.parse_date(row["db_submitted_at"]), course_id, int(row["semester"]))
            index[key] = row
    return index


def find_target_rows(values, header_row, start, end):
    """시트 값에서 채널이 '직접 지원'이고 기간 안에 드는 행을 찾습니다.

    Args:
        values: worksheet.get_all_values() 결과
        header_row: 헤더 행 번호 (1-based)
        start: 시작일 (datetime.date, 포함)
        end: 종료일 (datetime.date, 포함)

    Returns:
        [{"row_no", "name", "date", "channel_col", "old"}] 목록 (row_no는 1-based 시트 행 번호)
    """
    header_row = sync.find_header_row(values, header_row)
    headers = [h.strip() for h in values[header_row - 1]]
    if not all(t in headers for t in ("일자", "신청자 이름", "유입 채널")):
        raise ValueError(f"필수 헤더가 없습니다 ({header_row}행): {headers}")
    name_idx = headers.index("신청자 이름")
    date_idx = headers.index("일자")
    channel_idx = headers.index("유입 채널")

    targets = []
    for row_no, row in enumerate(values[header_row:], start=header_row + 1):
        name = sync.cell(row, name_idx)
        date = sync.parse_date(sync.cell(row, date_idx))
        channel = sync.cell(row, channel_idx)
        if not name or date is None or channel != TARGET_CHANNEL:
            continue
        if not (start <= date <= end):
            continue
        targets.append({"row_no": row_no, "name": name, "date": date, "channel_col": channel_idx, "old": channel})
    return targets


def plan_cohort(values, cohort_cfg, course_id, semester, ga_index, start, end):
    """기수 하나의 수정 계획(행별 새 채널)을 만듭니다.

    Args:
        values: 시트 값 2차원 리스트
        cohort_cfg: COURSES의 기수 설정 dict
        course_id: 과정 ID
        semester: 기수 번호
        ga_index: load_ga_by_date 결과
        start: 시작일
        end: 종료일

    Returns:
        (수정 목록, 통계 dict). 수정 목록 항목에는 행 번호·이전 값·새 값·GA 원본 값이 들어갑니다.
    """
    targets = find_target_rows(values, cohort_cfg.get("header_row", DEFAULT_HEADER_ROW), start, end)
    changes = []
    stats = {"대상": len(targets), "GA 매칭 없음": 0, "GA도 직접 지원": 0, "수정": 0}
    for target in targets:
        match = ga_index.get((target["name"], target["date"], course_id, semester))
        if match is None:
            stats["GA 매칭 없음"] += 1
            continue
        new_channel = reclassify(match, course_id)
        if new_channel is None:
            stats["GA도 직접 지원"] += 1
            continue
        stats["수정"] += 1
        changes.append({
            **target,
            "new": new_channel,
            "ga": f"{match['session_source']} / {match['session_medium']} / {match['session_campaign']}",
        })
    return changes, stats


def build_detail_changes(entries, ga_index, sheet_cache):
    """백업된 수정 행마다 유입 소재 및 키워드·캠페인 구분의 새 값을 계산합니다.

    재직자 과정은 캠페인을 기록하지 않으므로 소재만 계산합니다 (sync_ga_channels의 EMPLOYED_SKIP_FIELDS와 같은 기준).

    Args:
        entries: 백업 JSON의 수정 항목 목록
        ga_index: load_ga_by_date 결과
        sheet_cache: {(sheet_id, sheet_name): (값 2차원 리스트, 헤더 행 번호)} dict

    Returns:
        [{"sheet_id", "sheet_name", "label", "row_no", "col", "col_name", "old", "new"}] 목록
    """
    changes = []
    for entry in entries:
        match = ga_index.get((entry["name"], dt.date.fromisoformat(entry["date"]), entry["course_id"], entry["semester"]))
        if match is None:
            continue
        channel = entry["new"]
        material = sync.material_for(channel, match)
        if (match["session_source"], match["session_medium"]) == ("twitter", "board_all")                 and entry["course_id"] == "ai_data_intel":
            material = "X(dandan)"
        campaign = ""
        if COURSES[entry["course_id"]]["type"] != "employed":
            campaign = sync.campaign_for(channel, match)

        values, header_row = sheet_cache[(entry["sheet_id"], entry["sheet_name"])]
        headers = [h.strip() for h in values[header_row - 1]]
        for col_name, new_value in (("유입 소재 및 키워드", material), ("캠페인 구분", campaign)):
            if not new_value or col_name not in headers:
                continue
            col = headers.index(col_name)
            row = values[entry["row_no"] - 1]
            old = row[col].strip() if len(row) > col else ""
            if old == new_value:
                continue
            changes.append({"sheet_id": entry["sheet_id"], "sheet_name": entry["sheet_name"],
                            "label": entry["label"], "row_no": entry["row_no"], "col": col,
                            "col_name": col_name, "old": old, "new": new_value,
                            "name": entry["name"], "date": entry["date"]})
    return changes


def run_detail_fill(bq_client, gs_client, backup_path, apply):
    """백업 파일의 수정 행에 소재·캠페인 값을 채웁니다. apply가 False면 시트를 바꾸지 않습니다.

    Args:
        bq_client: bigquery.Client 객체
        gs_client: gspread 클라이언트
        backup_path: 채널 수정 백업 JSON 경로
        apply: True면 시트 기록
    """
    entries = json.loads(Path(backup_path).read_text(encoding="utf-8"))
    entries = [e for e in entries if e["new"] != TARGET_CHANNEL]
    logger.info("소재·캠페인 대상 행 %d건", len(entries))

    days = sorted({dt.date.fromisoformat(e["date"]) for e in entries})
    ga_index = load_ga_by_date(bq_client, days)

    sheet_cache = {}
    for e in entries:
        key = (e["sheet_id"], e["sheet_name"])
        if key not in sheet_cache:
            cohort_cfg = {"sheet_id": e["sheet_id"], "sheet_name": e["sheet_name"]}
            values = sync.read_sheet_values_with_retry(gs_client, cohort_cfg)
            sheet_cache[key] = (values, sync.find_header_row(values, DEFAULT_HEADER_ROW))

    changes = build_detail_changes(entries, ga_index, sheet_cache)
    for c in changes:
        logger.info("[%s] %s %s %s: '%s' -> '%s'", c["label"], c["date"], c["name"], c["col_name"], c["old"], c["new"])
    logger.info("소재·캠페인 수정 대상 %d칸", len(changes))

    if not apply or not changes:
        logger.info("드라이런 종료 (시트 변경 없음)" if not apply else "수정할 칸이 없습니다.")
        return

    stamp = dt.datetime.now(sync.KST).strftime("%Y%m%d_%H%M%S")
    BACKUP_DIR.mkdir(exist_ok=True)
    backup_out = BACKUP_DIR / f"direct_channel_detail_backup_{stamp}.json"
    backup_out.write_text(json.dumps(changes, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("백업 저장: %s", backup_out)

    by_sheet = defaultdict(list)
    for c in changes:
        by_sheet[(c["sheet_id"], c["sheet_name"], c["label"])].append(c)
    for (sheet_id, sheet_name, label), items in by_sheet.items():
        worksheet = gs_client.open_by_key(sheet_id).worksheet(sheet_name)
        data = [{"range": rowcol_to_a1(c["row_no"], c["col"] + 1), "values": [[c["new"]]]} for c in items]
        worksheet.batch_update(data, value_input_option="USER_ENTERED")
        logger.info("%s: %d칸 수정 완료", label, len(items))


def main():
    """CLI 진입점: 전 과정·기수를 검사하고, --apply 일 때만 시트의 유입 채널을 고칩니다."""
    parser = argparse.ArgumentParser(description="시트의 '직접 지원' 채널을 GA 매칭으로 재검증·수정")
    parser.add_argument("--start", type=sync.parse_cli_date, default=sync.APPLY_START_DATE,
                        help="검사 시작일 YYYY-MM-DD (기본: 반영 시작일 2026-10-28)")
    parser.add_argument("--end", type=sync.parse_cli_date, help="검사 종료일 YYYY-MM-DD (기본: 어제 KST)")
    parser.add_argument("--apply", action="store_true", help="실제로 시트 수정 (없으면 드라이런)")
    parser.add_argument("--details-from", default="",
                        help="채널 수정 백업 JSON 경로. 있으면 그 행들의 유입 소재·캠페인만 채움")
    args = parser.parse_args()

    yesterday = dt.datetime.now(sync.KST).date() - dt.timedelta(days=1)
    start, end = args.start, args.end or yesterday
    mode = "APPLY" if args.apply else "DRY-RUN"
    logger.info("실행 모드: %s, 기간: %s ~ %s", mode, start, end)

    bq_client = bigquery.Client(project=sync.BQ_PROJECT, credentials=sync.get_credentials(sync.BQ_SCOPES))
    gs_client = gspread.authorize(sync.get_credentials(sync.SHEETS_SCOPES))

    if args.details_from:
        run_detail_fill(bq_client, gs_client, args.details_from, args.apply)
        return

    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    ga_index = load_ga_by_date(bq_client, days)
    logger.info("GA 매칭 결과 %d건 로드", len(ga_index))

    all_changes = []
    report = []
    for course_id, course in COURSES.items():
        for semester, cohort_cfg in sorted(course["cohorts"].items()):
            label = f"{course['name']} {semester}기"
            try:
                values = sync.read_sheet_values_with_retry(gs_client, cohort_cfg)
            except Exception as error:  # 한 기수 실패가 전체를 멈추지 않도록 기록만 남김
                logger.error("%s 시트 읽기 실패: %s", label, error)
                report.append(f"{label}: 읽기 실패")
                continue
            changes, stats = plan_cohort(values, cohort_cfg, course_id, semester, ga_index, start, end)
            report.append(f"{label}: {stats}")
            for change in changes:
                change["course_id"] = course_id
                change["semester"] = semester
                change["sheet_id"] = cohort_cfg["sheet_id"]
                change["sheet_name"] = cohort_cfg["sheet_name"]
                change["label"] = label
                all_changes.append(change)

    for line in report:
        logger.info(line)
    logger.info("수정 대상 총 %d건", len(all_changes))
    for change in all_changes:
        logger.info("[%s] %s %s: %s -> %s (GA: %s)", change["label"], change["date"], change["name"],
                    change["old"], change["new"], change["ga"])

    if not args.apply or not all_changes:
        logger.info("드라이런 종료 (시트 변경 없음)" if not args.apply else "수정할 항목이 없습니다.")
        return

    # 수정 전 값을 백업 (복구 시 이 파일의 old 값을 다시 기록)
    stamp = dt.datetime.now(sync.KST).strftime("%Y%m%d_%H%M%S")
    BACKUP_DIR.mkdir(exist_ok=True)
    backup_path = BACKUP_DIR / f"direct_channel_fix_backup_{stamp}.json"
    backup_path.write_text(json.dumps(
        [{k: (v.isoformat() if isinstance(v, dt.date) else v) for k, v in c.items()} for c in all_changes],
        ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("백업 저장: %s", backup_path)

    # 시트별로 묶어서 한 번에 기록 (읽기·쓰기 요청 수 절감)
    by_sheet = defaultdict(list)
    for change in all_changes:
        by_sheet[(change["sheet_id"], change["sheet_name"], change["label"])].append(change)
    for (sheet_id, sheet_name, label), items in by_sheet.items():
        worksheet = gs_client.open_by_key(sheet_id).worksheet(sheet_name)
        data = [{"range": rowcol_to_a1(c["row_no"], c["channel_col"] + 1), "values": [[c["new"]]]} for c in items]
        worksheet.batch_update(data, value_input_option="USER_ENTERED")
        logger.info("%s: %d건 수정 완료", label, len(items))


if __name__ == "__main__":
    main()
