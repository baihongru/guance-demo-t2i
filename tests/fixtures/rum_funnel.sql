-- Local SQLite test query. calculate() populates events with deduplicated input rows.
-- :start_ms <= login < :end_ms; every step is within :window_ms of that login.
WITH
cohort AS (
  SELECT * FROM events WHERE action_name = 'login_success' AND flow_origin = 'login'
    AND occurred_at_ms >= :start_ms AND occurred_at_ms < :end_ms
),
eligible AS (
  SELECT e.* FROM events e JOIN cohort c USING (flow_id)
  WHERE e.occurred_at_ms >= c.occurred_at_ms AND e.occurred_at_ms <= c.occurred_at_ms + :window_ms
    AND e.event_order > c.event_order AND e.flow_started_at_ms = c.flow_started_at_ms
),
ready AS (
  SELECT * FROM eligible WHERE action_name = 'prompt_ready' AND attempt_id IS NOT NULL
),
requested AS (
  SELECT DISTINCT q.* FROM eligible q JOIN ready p USING (flow_id, attempt_id)
  WHERE q.action_name = 'generation_requested' AND q.event_order > p.event_order AND q.occurred_at_ms >= p.occurred_at_ms
),
bindings AS (
  SELECT DISTINCT flow_id, attempt_id, task_id FROM eligible
  WHERE task_id IS NOT NULL AND attempt_id IS NOT NULL
    AND (action_name = 'generation_finished' OR (action_name = 'image_download_requested' AND attribution = 'current_attempt'))
),
unique_bindings AS (
  SELECT * FROM bindings b WHERE
    (SELECT count(*) FROM bindings x WHERE x.flow_id = b.flow_id AND x.attempt_id = b.attempt_id) = 1 AND
    (SELECT count(*) FROM bindings x WHERE x.flow_id = b.flow_id AND x.task_id = b.task_id) = 1
),
terminals AS (
  SELECT *, row_number() OVER (PARTITION BY flow_id, attempt_id ORDER BY event_order) AS observation
  FROM eligible WHERE action_name = 'generation_finished'
),
finished AS (
  SELECT DISTINCT f.* FROM terminals f JOIN requested q USING (flow_id, attempt_id)
    JOIN unique_bindings b USING (flow_id, attempt_id, task_id)
  WHERE f.observation = 1 AND f.result = 'success' AND f.event_order > q.event_order AND f.occurred_at_ms >= q.occurred_at_ms
),
downloaded AS (
  SELECT DISTINCT d.* FROM eligible d JOIN finished f USING (flow_id, attempt_id, task_id)
  WHERE d.action_name = 'image_download_requested' AND d.attribution = 'current_attempt'
    AND d.event_order > f.event_order AND d.occurred_at_ms >= f.occurred_at_ms
)
SELECT 1 AS step, 'login_success' AS name, count(DISTINCT flow_id) AS flows FROM cohort
UNION ALL SELECT 2, 'prompt_ready', count(DISTINCT flow_id) FROM ready
UNION ALL SELECT 3, 'generation_requested', count(DISTINCT flow_id) FROM requested
UNION ALL SELECT 4, 'generation_finished:success', count(DISTINCT flow_id) FROM finished
UNION ALL SELECT 5, 'image_download_requested', count(DISTINCT flow_id) FROM downloaded
ORDER BY step;
