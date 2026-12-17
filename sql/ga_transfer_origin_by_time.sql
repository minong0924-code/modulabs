-- 이관 누락 인원의 출발 과정 GA 유입 정보를 신청 시각으로 찾는 쿼리 (내부 DB에 신청 기록이 없는 2.3 전용 이관 건용)
-- 파라미터: @target_date (DATE, 2.3 신청일 KST), @origin_ts (TIMESTAMP, 2.3 신청 시각을 UTC로 변환한 값), @course_code (STRING, 출발 과정 코드 예: 'EDATA')
-- 출발 과정 페이지의 Apply_step2 이벤트 중 신청 시각 ±10분 안의 이벤트를 봅니다.
-- 결과는 후보 사용자별 한 행입니다. 호출하는 쪽에서 후보가 한 명일 때만 채택합니다 (여러 명이면 자동으로 정하지 않음).

WITH candidate_events AS (
  SELECT
    user_pseudo_id,
    TIMESTAMP_MICROS(event_timestamp) AS event_ts_utc
  FROM (
    SELECT
      user_pseudo_id,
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
    -- 테이블 날짜는 KST 기준이라 자정 근처 ±10분을 위해 앞뒤 하루를 함께 봅니다
    WHERE _TABLE_SUFFIX BETWEEN FORMAT_DATE('%Y%m%d', DATE_SUB(@target_date, INTERVAL 1 DAY))
                            AND FORMAT_DATE('%Y%m%d', DATE_ADD(@target_date, INTERVAL 1 DAY))
      AND event_name = 'Apply_step2'
  )
  WHERE match_course_code = @course_code
    AND ABS(TIMESTAMP_DIFF(TIMESTAMP_MICROS(event_timestamp), @origin_ts, SECOND)) <= 600
),
candidates AS (
  SELECT DISTINCT user_pseudo_id FROM candidate_events
),
first_traffic AS (
  -- 후보 사용자의 2026-01-01 이후 첫 유입 출처 (sql/ga_transfer_origin_match.sql과 같은 기준)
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
    WHERE _TABLE_SUFFIX BETWEEN '20260101' AND FORMAT_DATE('%Y%m%d', DATE_ADD(@target_date, INTERVAL 1 DAY))
      AND user_pseudo_id IN (SELECT user_pseudo_id FROM candidates)
  )
  WHERE src IS NOT NULL
  QUALIFY ROW_NUMBER() OVER (PARTITION BY user_pseudo_id ORDER BY event_timestamp ASC) = 1
)

SELECT
  c.user_pseudo_id,
  COALESCE(t.first_source, '(unmatched)') AS session_source,
  COALESCE(t.first_medium, '(none)') AS session_medium,
  COALESCE(t.first_campaign, '(not set)') AS session_campaign,
  COALESCE(t.first_content, '(not set)') AS session_content,
  COALESCE(t.first_term, '(not set)') AS session_term
FROM candidates AS c
LEFT JOIN first_traffic AS t
  ON t.user_pseudo_id = c.user_pseudo_id;
