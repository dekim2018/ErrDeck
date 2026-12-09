-- 긴 기간의 순위 조회(30일 횟수순, 사용자순)를 위한 시간 단위, 일 단위 집계(ADR 0014, 63 이슈).
-- 분 단위 집계는 지문 하나의 기간을 찾기 좋게 (프로젝트, 지문, 분) 순서라, 프로젝트 전체를 기간으로 합치는 순위 조회는
-- 30일치(1억 건 실험에서 969만 행)를 모두 읽었다. 굵은 집계는 기간으로 이어 읽도록 (프로젝트, 시각, 지문) 순서로 둔다.
-- 사용자 수는 분 단위와 같은 uniq 상태를 쓴다. uniq 상태는 합치는 순서와 상관없이 같은 값을 내므로 굵게 합쳐도 오차가 늘지 않는다.
CREATE TABLE IF NOT EXISTS issue_stats_1h (
  project_id    UInt32,
  fingerprint   FixedString(32),
  hour          DateTime,
  times         SimpleAggregateFunction(sum, UInt64),
  users         AggregateFunction(uniq, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(hour)
ORDER BY (project_id, hour, fingerprint)
TTL hour + INTERVAL 1 YEAR;

CREATE TABLE IF NOT EXISTS issue_stats_1d (
  project_id    UInt32,
  fingerprint   FixedString(32),
  day           Date,
  times         SimpleAggregateFunction(sum, UInt64),
  users         AggregateFunction(uniq, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (project_id, day, fingerprint)
TTL day + INTERVAL 1 YEAR;

-- 이미 쌓인 분 단위 집계를 옮길 때 쓰는 빈 테이블. 여기서 다 만든 뒤 파티션째 붙여(ATTACH PARTITION FROM) 반쯤 옮긴 상태가
-- 조회에 보이지 않게 한다.
CREATE TABLE IF NOT EXISTS issue_stats_1h_backfill AS issue_stats_1h;

CREATE TABLE IF NOT EXISTS issue_stats_1d_backfill AS issue_stats_1d;

-- 경계 시각과 옮기기의 진행. 경계 시각 이후의 건수는 구체화 뷰가, 그 전은 옮기기가 채운다. 둘이 겹치거나 비는 구간이 없다.
CREATE TABLE IF NOT EXISTS issue_stats_rollup_state (
  step     String,
  cutoff   DateTime,
  done_at  DateTime DEFAULT now()
)
ENGINE = MergeTree
ORDER BY step;

-- 경계 시각은 api 가 이 파일을 처음 실행하는 시각의 다음 정각이다. 이 문장이 다시 실행되어도 처음 값을 지킨다.
INSERT INTO issue_stats_rollup_state (step, cutoff)
SELECT 'cutoff', toDateTime(${rollup_cutoff})
WHERE (SELECT count() FROM issue_stats_rollup_state WHERE step = 'cutoff') = 0;

-- 구체화 뷰는 경계 시각을 상태 테이블에서 읽는다. 파일이 중간에 멈췄다 다시 돌아 자리 표시 값이 바뀌어도 경계가 하나로 남는다.
CREATE MATERIALIZED VIEW IF NOT EXISTS issue_stats_1h_mv TO issue_stats_1h AS
SELECT
  project_id,
  fingerprint,
  toStartOfHour(timestamp)                 AS hour,
  sum(toUInt64(count))                     AS times,
  uniqStateIf(user_hash, user_hash != 0)   AS users
FROM event_ticks
WHERE timestamp >= (SELECT min(cutoff) FROM issue_stats_rollup_state WHERE step = 'cutoff')
GROUP BY project_id, fingerprint, hour;

CREATE MATERIALIZED VIEW IF NOT EXISTS issue_stats_1d_mv TO issue_stats_1d AS
SELECT
  project_id,
  fingerprint,
  toDate(timestamp)                        AS day,
  sum(toUInt64(count))                     AS times,
  uniqStateIf(user_hash, user_hash != 0)   AS users
FROM event_ticks
WHERE timestamp >= (SELECT min(cutoff) FROM issue_stats_rollup_state WHERE step = 'cutoff')
GROUP BY project_id, fingerprint, day;
