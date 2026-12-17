-- 이관 입과 전 원래 과정(출발 과정)의 GA 유입 정보를 찾는 쿼리 (이관 누락 인원 유입 경로 보정용)
-- 파라미터: @target_date (DATE, 신청일), @name (STRING, 신청자 이름), @course_code (STRING, 출발 과정 코드 예: 'AI-AGENT')
-- 매칭 기준은 sql/ga_applicant_match.sql과 같습니다: uuid == user_id 우선, 없으면 신청 시각 ±10분 안의 가장 가까운 이벤트.
-- 출발 과정 페이지의 Apply_step2 이벤트만 봅니다. 출처를 확인할 수 없으면 session_source = '(unmatched)'.

WITH db_apply AS (
  -- 같은 이름·신청일의 KDT 신청 기록
  SELECT
    CAST(uuid AS STRING) AS uuid,
    TIMESTAMP_SUB(CAST(submitted_at AS TIMESTAMP), INTERVAL 9 HOUR) AS submitted_ts_utc
  FROM `modulabs-ga-workspace.Modulabs_internal_DB.KDT_Daily_Apply`
  WHERE name = @name
    AND DATE(CAST(submitted_at AS TIMESTAMP)) = @target_date
),
ga_origin_events AS (
  -- 신청일 테이블의 출발 과정 Apply_step2 이벤트
  SELECT
    user_pseudo_id,
    CAST(user_id AS STRING) AS user_id,
    TIMESTAMP_MICROS(event_timestamp) AS event_ts_utc
  FROM (
    SELECT
      user_pseudo_id,
      user_id,
      event_timestamp,
      CASE
        WHEN (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'page_location') LIKE '%/engr%' THEN 'ENGR'
        WHEN (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'page_location') LIKE '%/research%' THEN 'RESEARCH'
        WHEN (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'page_location') LIKE '%/edata%' THEN 'EDATA'
        WHEN (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'page_location') LIKE '%/egigae%' THEN 'EGIGAE'
        WHEN (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'page_location') LIKE '%/ellm%' THEN 'ELLM'
        WHEN (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'page_location') LIKE '%/ai-data%' THEN 'AI-DATA'
        WHEN (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'page_location') LIKE '%/ai-agent%' THEN 'AI-AGENT'
        WHEN (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'page_location') LIKE '%/llm-engr%' THEN 'LLM-ENGR'
        WHEN (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'page_location') LIKE '%/private-ai%' THEN 'PRIVATE-AI'
        ELSE 'ETC'
      END AS match_course_code
    FROM `modulabs-ga-workspace.analytics_373566527.events_*`
    WHERE _TABLE_SUFFIX = FORMAT_DATE('%Y%m%d', @target_date)
      AND event_name = 'Apply_step2'
  )
  WHERE match_course_code = @course_code
),
candidates AS (
  SELECT
    e.user_pseudo_id,
    IF(d.uuid IS NOT NULL AND d.uuid = e.user_id, 0, 1) AS priority,
    ABS(TIMESTAMP_DIFF(d.submitted_ts_utc, e.event_ts_utc, SECOND)) AS gap_sec
  FROM db_apply AS d
  JOIN ga_origin_events AS e
    ON (d.uuid IS NOT NULL AND d.uuid = e.user_id)
    OR ABS(TIMESTAMP_DIFF(d.submitted_ts_utc, e.event_ts_utc, SECOND)) <= 600
),
best AS (
  SELECT user_pseudo_id
  FROM candidates
  QUALIFY ROW_NUMBER() OVER (ORDER BY priority, gap_sec) = 1
),
first_traffic AS (
  -- 후보 사용자의 전 기간 첫 유입 출처 (sql/ga_applicant_match.sql과 같은 기준)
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
      AND user_pseudo_id IN (SELECT user_pseudo_id FROM best)
  )
  WHERE src IS NOT NULL
  QUALIFY ROW_NUMBER() OVER (PARTITION BY user_pseudo_id ORDER BY event_timestamp ASC) = 1
)

SELECT
  COALESCE(t.first_source, '(unmatched)') AS session_source,
  COALESCE(t.first_medium, '(none)') AS session_medium,
  COALESCE(t.first_campaign, '(not set)') AS session_campaign,
  COALESCE(t.first_content, '(not set)') AS session_content,
  COALESCE(t.first_term, '(not set)') AS session_term
FROM best AS b
LEFT JOIN first_traffic AS t
  ON t.user_pseudo_id = b.user_pseudo_id;
