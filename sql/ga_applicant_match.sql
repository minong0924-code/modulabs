-- 내부 지원자 DB와 GA 데이터를 매칭하는 일별 쿼리
-- 파라미터: @target_date (DATE) - 처리할 지원 일자 (예: DATE '2026-10-28')
--
-- 매칭 순서 (지원자 1명당 1행):
--   1) DB uuid == GA user_id 인 Apply_step2 이벤트 (과정 코드 일치)
--   2) 1)이 없으면 제출 시각 ±10분 안에서 가장 가까운 Apply_step2 이벤트 (과정 코드 일치)
-- 유입 출처: 매칭된 GA 사용자의 전 기간(2026-01-01 ~ 신청일) 첫 유입 출처 (첫 방문 기준)
-- 매칭되지 않았거나 출처를 확인할 수 없으면 session_source = '(unmatched)' (시트 채널 '기타(유입경로 확인X)')

WITH internal_db AS (
  SELECT
    CAST(submitted_at AS TIMESTAMP) AS submitted_ts_kst,
    TIMESTAMP_SUB(CAST(submitted_at AS TIMESTAMP), INTERVAL 9 HOUR) AS submitted_ts_utc,
    FORMAT_TIMESTAMP('%Y-%m-%d %H:%M:%S', CAST(submitted_at AS TIMESTAMP)) AS submitted_at_seoul,
    CAST(uuid AS STRING) AS uuid,
    name,
    apply_id,
    course,
    semester,
    applicant_birth
  FROM `modulabs-ga-workspace.Modulabs_internal_DB.KDT_Daily_Apply`
  WHERE name IS NOT NULL
    AND DATE(CAST(submitted_at AS TIMESTAMP)) = @target_date
    AND course IN ('AI-AGENT','AI-DATA','LLM-ENGR','PRIVATE-AI','RESEARCH','EGIGAE','EDATA','ELLM','ENGR')
),
ga_events AS (
  -- 신청일 테이블의 Apply_step2 이벤트 (과정 코드 포함). 이벤트 단위로 보관해 가장 가까운 시각을 고릅니다.
  SELECT
    user_pseudo_id,
    CAST(user_id AS STRING) AS user_id,
    TIMESTAMP_MICROS(event_timestamp) AS event_ts_utc,
    CASE
      WHEN page_url LIKE '%/engr%' THEN 'ENGR'
      WHEN page_url LIKE '%/research%' THEN 'RESEARCH'
      WHEN page_url LIKE '%/edata%' THEN 'EDATA'
      WHEN page_url LIKE '%/egigae%' THEN 'EGIGAE'
      WHEN page_url LIKE '%/ellm%' THEN 'ELLM'
      WHEN page_url LIKE '%/ai-data%' THEN 'AI-DATA'
      WHEN page_url LIKE '%/ai-agent%' THEN 'AI-AGENT'
      WHEN page_url LIKE '%/llm-engr%' THEN 'LLM-ENGR'
      WHEN page_url LIKE '%/private-ai%' THEN 'PRIVATE-AI'
      ELSE 'ETC'
    END AS match_course_code
  FROM (
    SELECT
      user_pseudo_id,
      user_id,
      event_timestamp,
      (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'page_location') AS page_url
    FROM `modulabs-ga-workspace.analytics_373566527.events_*`
    WHERE _TABLE_SUFFIX = FORMAT_DATE('%Y%m%d', @target_date)
      AND event_name = 'Apply_step2'
  )
),
candidates AS (
  -- uuid가 같으면 우선(0), 아니면 시각 차이 ±10분 이내만 후보(1). 과정 코드가 같아야 합니다.
  SELECT
    db.apply_id,
    e.user_pseudo_id,
    IF(db.uuid IS NOT NULL AND db.uuid = e.user_id, 0, 1) AS priority,
    ABS(TIMESTAMP_DIFF(db.submitted_ts_utc, e.event_ts_utc, SECOND)) AS gap_sec
  FROM internal_db AS db
  JOIN ga_events AS e
    ON db.course = e.match_course_code
  WHERE (db.uuid IS NOT NULL AND db.uuid = e.user_id)
     OR ABS(TIMESTAMP_DIFF(db.submitted_ts_utc, e.event_ts_utc, SECOND)) <= 600
),
best AS (
  -- 지원자 1명당 가장 적합한 GA 사용자 1명
  SELECT apply_id, user_pseudo_id
  FROM candidates
  QUALIFY ROW_NUMBER() OVER (PARTITION BY apply_id ORDER BY priority, gap_sec) = 1
),
first_traffic AS (
  -- 후보 사용자들의 전 기간 첫 유입 출처 (출처 값이 있는 이벤트 중 가장 빠른 것)
  SELECT
    user_pseudo_id,
    src AS first_source,
    med AS first_medium,
    camp AS first_campaign,
    cont AS first_content,
    trm AS first_term
  FROM (
    SELECT
      user_pseudo_id,
      event_timestamp,
      COALESCE(collected_traffic_source.manual_source, traffic_source.source) AS src,
      COALESCE(collected_traffic_source.manual_medium, traffic_source.medium) AS med,
      COALESCE(collected_traffic_source.manual_campaign_name, traffic_source.name) AS camp,
      (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'content') AS cont,
      (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'term') AS trm
    FROM `modulabs-ga-workspace.analytics_373566527.events_*`
    WHERE _TABLE_SUFFIX BETWEEN '20260101' AND FORMAT_DATE('%Y%m%d', @target_date)
      AND user_pseudo_id IN (SELECT user_pseudo_id FROM ga_events)
  )
  WHERE src IS NOT NULL
  QUALIFY ROW_NUMBER() OVER (PARTITION BY user_pseudo_id ORDER BY event_timestamp ASC) = 1
)

-- 최종 조인: 매칭 실패(또는 출처 확인 불가)는 '(unmatched)'로 표시해 '직접 지원'과 구분
SELECT
  db.submitted_at_seoul AS db_submitted_at,
  db.apply_id,
  db.name,
  db.course,
  db.semester,
  db.applicant_birth,
  COALESCE(t.first_source, '(unmatched)') AS session_source,
  COALESCE(t.first_medium, '(none)') AS session_medium,
  COALESCE(t.first_campaign, '(not set)') AS session_campaign,
  COALESCE(t.first_content, '(not set)') AS session_content,
  COALESCE(t.first_term, '(not set)') AS session_term
FROM internal_db AS db
LEFT JOIN best AS b
  ON b.apply_id = db.apply_id
LEFT JOIN first_traffic AS t
  ON t.user_pseudo_id = b.user_pseudo_id
ORDER BY db.course DESC, db_submitted_at ASC;
