-- 이관 입과 전 원래 과정(출발 과정)의 GA 유입 정보를 찾는 쿼리 (이관 누락 인원 유입 경로 보정용)
-- 파라미터: @target_date (DATE, 신청일), @name (STRING, 신청자 이름), @course_code (STRING, 출발 과정 코드 예: 'AI-AGENT')
-- 신청자 uuid는 원래 과정 신청 시점의 GA 사용자와 같은 uuid(user_id)로 연결하고, 출발 과정 페이지의 Apply_step2 이벤트만 봅니다.

WITH db_apply AS (
  -- 같은 이름·신청일의 KDT 신청 기록 (uuid가 없으면 신청 시각으로 GA 이벤트와 맞춤, sql/ga_applicant_match.sql과 같은 기준)
  SELECT
    CAST(uuid AS STRING) AS uuid,
    TIMESTAMP_SUB(CAST(submitted_at AS TIMESTAMP), INTERVAL 9 HOUR) AS submitted_ts_utc
  FROM `modulabs-ga-workspace.Modulabs_internal_DB.KDT_Daily_Apply`
  WHERE name = @name
    AND DATE(CAST(submitted_at AS TIMESTAMP)) = @target_date
),
all_traffic_info AS (
  SELECT
    user_pseudo_id,
    ARRAY_AGG(COALESCE(collected_traffic_source.manual_source, traffic_source.source) ORDER BY event_timestamp ASC LIMIT 1)[OFFSET(0)] AS first_source,
    ARRAY_AGG(COALESCE(collected_traffic_source.manual_medium, traffic_source.medium) ORDER BY event_timestamp ASC LIMIT 1)[OFFSET(0)] AS first_medium,
    ARRAY_AGG(COALESCE(collected_traffic_source.manual_campaign_name, traffic_source.name) ORDER BY event_timestamp ASC LIMIT 1)[OFFSET(0)] AS first_campaign,
    ARRAY_AGG((SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'content') ORDER BY (CASE WHEN (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'content') IS NULL THEN 1 ELSE 0 END) ASC, event_timestamp ASC LIMIT 1)[OFFSET(0)] AS first_content,
    ARRAY_AGG((SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'term') ORDER BY (CASE WHEN (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'term') IS NULL THEN 1 ELSE 0 END) ASC, event_timestamp ASC LIMIT 1)[OFFSET(0)] AS first_term
  FROM `modulabs-ga-workspace.analytics_373566527.events_*`
  WHERE _TABLE_SUFFIX = FORMAT_DATE('%Y%m%d', @target_date)
  GROUP BY user_pseudo_id
),
ga_origin_events AS (
  SELECT
    user_pseudo_id,
    user_id,
    MIN(event_ts_utc) AS event_ts_utc
  FROM (
    SELECT
      user_pseudo_id,
      CAST(user_id AS STRING) AS user_id,
      TIMESTAMP_MICROS(event_timestamp) AS event_ts_utc,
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
  GROUP BY user_pseudo_id, user_id
)

SELECT
  COALESCE(t.first_source, 'direct') AS session_source,
  COALESCE(t.first_medium, '(none)') AS session_medium,
  COALESCE(t.first_campaign, '(not set)') AS session_campaign,
  COALESCE(t.first_content, '(not set)') AS session_content,
  COALESCE(t.first_term, '(not set)') AS session_term
FROM db_apply AS d
JOIN ga_origin_events AS e
  ON (d.uuid IS NOT NULL AND d.uuid = e.user_id)
  OR (d.uuid IS NULL AND ABS(TIMESTAMP_DIFF(d.submitted_ts_utc, e.event_ts_utc, SECOND)) <= 10)
LEFT JOIN all_traffic_info AS t ON e.user_pseudo_id = t.user_pseudo_id
QUALIFY ROW_NUMBER() OVER (ORDER BY e.event_ts_utc ASC) = 1
