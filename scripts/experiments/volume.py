#!/usr/bin/env python3
"""대용량 조회 실험(61 이슈). 30일치 이벤트 1억 건이 쌓인 프로젝트에서 콘솔 조회가 얼마나 걸리는가.

    python3 scripts/experiments/volume.py [--events=100000000] [--issues=10000] [--transactions=10000000] [--skip-fill]
    python3 scripts/experiments/volume.py --skip-fill --sequential   # 넣어 둔 데이터로 단건 응답 시간만

지금까지의 실험은 몇 분짜리 부하라 저장소에 쌓인 양이 적었다. 이 실험은 30일 보관(10.2) 기간을 꽉 채운 상태를 만든다.
데이터는 수집 경로(ingest, worker)를 거치지 않고 저장소에 바로 넣는다. 수집 경로의 처리량은 18.2, 18.3 에서 이미 쟀고,
1억 건을 수집 경로로 넣으면 worker 처리량(초당 약 1만 2천 건)으로 2시간 넘게 걸리기 때문이다. 대신 worker 가 쓰는 것과
같은 모양으로 넣는다.

  - 건수: worker 처럼 event_ticks(Null 엔진)에 넣어 구체화 뷰가 issue_stats_1m 에 합치게 한다.
  - 원본: 이슈당 분당 100건 상한(10.3)을 그대로 적용한다. 분마다 min(건수, 100)개만 events 에 넣는다.
  - 원본의 payload: 데모 앱이 실제로 보낸 원본(스프링 예외)을 틀로 쓰고 이벤트마다 event_id, 시각, 줄 번호, 사용자를 바꾼다.
    틀이 없으면 loadgen 과 같은 모양으로 만든다.
  - 이슈: worker 처럼 PostgreSQL 의 issues, issue_fingerprints 에 지문마다 하나씩. 처음과 마지막 발생은 집계에서 읽는다.
  - 트랜잭션: 7일 보관(10.4)을 채운다. 엔드포인트 30개, 트랜잭션마다 스팬 2~14개.

데이터 모양(실제 장애의 모양을 흉내 낸다)
  - 평소 에러 10%: 이슈 1만 개에 30일 동안 고르게 퍼짐. 앞 번호 이슈일수록 자주 남(제곱 분포).
  - 장애 폭주 90%: 30번의 장애, 한 번에 이슈 하나가 3시간 동안 분당 약 1만 7천 건.
    폭주는 원본 상한에 걸려 원본이 거의 남지 않는다. 받은 수와 저장한 원본 수의 차이가 여기서 난다.

측정
  - api 를 거친 조회(로그인, 권한 확인, PostgreSQL, ClickHouse 를 모두 지남)를 loadgen http 로 초당 5번, 30초씩.
  - 같은 시간의 ClickHouse query_log 에서 조회 종류별 읽은 행, 읽은 바이트, 메모리, 걸린 시간.
  - 가장 무거운 조회(30일 횟수 정렬)는 초당 20번도 걸어 동시 조회 상한(CHOICES 17-7)에서 어떻게 되는지 본다.
  - 테이블별 행 수, 압축 전후 크기.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import resources as r  # noqa: E402

ROOT = r.ROOT
SYSTEM = "대용량 실험"
SLUG = "volume"
DAY = 86_400
INCIDENTS = 30
INCIDENT_MINUTES = 180
CHUNK = 10_000_000


def arg(name, default):
    for a in sys.argv[1:]:
        if a.startswith(f"--{name}="):
            return type(default)(a.split("=", 1)[1])
    return default


EVENTS = arg("events", 100_000_000)
ISSUES = arg("issues", 10_000)
TRANSACTIONS = arg("transactions", 10_000_000)
SKIP_FILL = "--skip-fill" in sys.argv
# 원본 넣기가 중간에 멈췄을 때 그 날(1~30)부터 이어서 넣는다. 건수와 그 앞날의 원본은 그대로 둔다.
RAW_FROM = arg("raw-from", 1)


def psql(sql, *extra):
    return r.sh(["docker", "compose", "exec", "-T", "postgres", "psql", "-U", "errdeck", "-v", "ON_ERROR_STOP=1",
                 "-At", *extra, "-c", sql]).strip()


def ch(query, timeout=3600):
    """실험 데이터를 넣는 쪽은 관리자 계정(errdeck)이다. api 사용자의 10초, 512MB 상한은 조회에만 건다."""
    return r.sh(["docker", "compose", "exec", "-T", "clickhouse", "clickhouse-client", "--user", "errdeck",
                 "--password", "errdeck", "-d", "errdeck", "--max_execution_time=0", "-q", query], timeout=timeout).strip()


def ch_json(query):
    out = ch(query + " FORMAT JSONEachRow")
    return [json.loads(line) for line in out.splitlines() if line]


# ------------------------------------------------------------------ 프로젝트

def project_id():
    existing = psql(f"SELECT id FROM projects WHERE slug = '{SLUG}'")
    if existing:
        return int(existing)
    psql(f"INSERT INTO systems (name) VALUES ('{SYSTEM}') ON CONFLICT (name) DO NOTHING")
    return int(psql("INSERT INTO projects (system_id, slug, platform, allowed_origins, rate_limit_per_min) "
                    f"SELECT id, '{SLUG}', 'spring', '{{}}', 10000000 FROM systems WHERE name = '{SYSTEM}' RETURNING id").split()[0])


def clear(project):
    r.log(f"프로젝트 {project} 의 이전 실험 데이터 지우기")
    for table in ("events", "issue_stats_1m", "transactions"):
        ch(f"ALTER TABLE {table} DELETE WHERE project_id = {project} SETTINGS mutations_sync = 1")
    psql(f"DELETE FROM issue_fingerprints WHERE project_id = {project}; DELETE FROM issues WHERE project_id = {project}")


# ------------------------------------------------------------------ 데이터 넣기

def window(now, days):
    """보관 기간(TTL)은 날짜 파티션 단위로 지운다. 넣는 동안 가장 오래된 날의 파티션이 지워지지 않게 시작을 (days-1)일 전
    0시(UTC)로 둔다. 그래서 실제로 채우는 기간은 days 보다 조금 짧다."""
    start = now // DAY * DAY - (days - 1) * DAY
    return start, now - start


def fp(n_expr):
    """지문 번호를 worker 의 지문과 같은 모양(16진수 32자)으로."""
    return f"toFixedString(lower(hex(MD5(concat('volume-', toString({n_expr}))))), 32)"


def fill_counts(project, now):
    """건수를 event_ticks 로 넣는다. 구체화 뷰가 issue_stats_1m 으로 합친다(worker 와 같은 길)."""
    start, span = window(now, 30)
    background = EVENTS // 10
    burst = EVENTS - background
    per_incident = burst // INCIDENTS
    # 평소 에러: 이슈 번호는 제곱 분포(앞 번호가 자주 남), 시각은 30일에 고르게. 사용자 8% 는 익명(0).
    done = 0
    while done < background:
        n = min(CHUNK, background - done)
        ch(f"""INSERT INTO event_ticks (project_id, fingerprint, timestamp, count, user_hash)
               SELECT {project}, {fp('toUInt32(floor(pow(randCanonical(), 2) * ' + str(ISSUES) + '))')},
                      toDateTime64({start} + rand(1) % {span}, 3), 1,
                      if(rand(2) % 100 < 8, 0, cityHash64('user', rand(3) % 50000))
               FROM numbers({n})""")
        done += n
        r.log(f"평소 에러 {done:,} / {background:,}")
    # 장애 폭주: 장애 i 는 이슈 i*7 이 30일 중 고른 시각부터 3시간. 사용자 2만 명 안에서.
    for i in range(INCIDENTS):
        at = start + (i * 997_331) % (span - INCIDENT_MINUTES * 60)
        ch(f"""INSERT INTO event_ticks (project_id, fingerprint, timestamp, count, user_hash)
               SELECT {project}, {fp(i * 7)}, toDateTime64({at} + rand(1) % {INCIDENT_MINUTES * 60}, 3), 1,
                      cityHash64('user', rand(2) % 20000)
               FROM numbers({per_incident})""")
        r.log(f"장애 {i + 1}/{INCIDENTS} ({per_incident:,}건)")
    return background + per_incident * INCIDENTS


def payload_template():
    """데모 앱(9001)의 /demo/unhandled 가 실제로 보낸 원본 하나(스프링 MVC 를 지나는 스택 프레임 56개, 약 8.5KB).
    이벤트마다 바뀌는 값을 자리 표시로 바꾼다. 없으면 None."""
    rows = ch_json("SELECT payload FROM events WHERE project_id = 9001 "
                   "AND exc_type = 'java.lang.ArrayIndexOutOfBoundsException' ORDER BY length(payload) DESC LIMIT 1")
    if not rows:
        return None
    text = rows[0]["payload"]
    event = json.loads(text)
    exc = event["exceptions"][0]
    for value, mark in ((event["event_id"], "EVENT_ID"), (event["timestamp"], "TIMESTAMP"),
                        (event.get("trace_id", "TRACE_ID"), "TRACE_ID"), (exc["type"], "EXC_TYPE"),
                        (exc["value"], "EXC_MESSAGE"), (event["environment"], "production"),
                        (event["release"], "volume@1.0.0")):
        text = text.replace(json.dumps(value, ensure_ascii=False), json.dumps(mark))
    return text


def sql_string(s):
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


def fill_events(project, now, first_day=1):
    """분마다 min(건수, 100)개의 원본. 하루씩 끊어 넣어 GROUP BY 의 메모리를 묶는다. 원본 한 행이 8KB 가 넘어 기본 블록
    (6만 5천 행)으로 만들면 ClickHouse 메모리 상한(1.5GB)을 넘으므로 블록을 작게 둔다."""
    template = payload_template()
    r.log(f"원본 틀: {'데모 앱 원본 ' + str(len(template)) + '바이트' if template else '없음, loadgen 모양'}")
    if template is None:
        template = json.dumps({
            "event_id": "EVENT_ID", "timestamp": "TIMESTAMP", "level": "error", "platform": "java",
            "environment": "production", "release": "volume@1.0.0", "trace_id": "TRACE_ID",
            "exception": [{"type": "EXC_TYPE", "value": "EXC_MESSAGE", "frames": [
                {"module": f"com.errdeck.volume.Service{k}", "function": f"handle{k}", "filename": "Service.java",
                 "lineno": 100 + k, "in_app": k < 4} for k in range(24)]}],
        }, ensure_ascii=False)
    start, _ = window(now, 30)
    for d in range(first_day - 1, 30):
        day_from, day_to = start + d * DAY, start + (d + 1) * DAY
        for attempt in range(5):
            # 날짜가 곧 파티션이라, 실패한 날은 파티션째 지우고 다시 넣으면 반쯤 들어간 행이 남지 않는다.
            # 이 프로젝트만 쓰는 실험 환경이라 다른 프로젝트의 같은 날 원본도 함께 지워진다.
            ch(f"ALTER TABLE events DROP PARTITION '{time.strftime('%Y-%m-%d', time.gmtime(day_from))}'")
            wait_merges(quiet=True)
            try:
                insert_day(project, template, day_from, day_to)
                break
            except RuntimeError as e:
                if "MEMORY_LIMIT_EXCEEDED" not in str(e) or attempt == 4:
                    raise
                r.log(f"원본 {d + 1}일째 메모리 상한, 다시 넣음")
        r.log(f"원본 {d + 1}/30 일")
    return int(ch(f"SELECT count() FROM events WHERE project_id = {project}"))


def insert_day(project, template, day_from, day_to):
        ch(f"""INSERT INTO events (project_id, event_id, fingerprint, timestamp, received_at, environment, release, level,
                                   exc_type, message, user_hash, trace_id, tags, restored, payload)
               SELECT project_id, generateUUIDv4(k) AS id, fingerprint, ts, ts + toIntervalMillisecond(rand(k) % 900),
                      'production', 'volume@1.' || toString(toDayOfMonth(minute) % 5) || '.0', 'error',
                      exc, msg, cityHash64('user', rand(k + 1) % 50000), toFixedString(lower(hex(MD5(toString(id)))), 32) AS trace,
                      map('server_name', 'volume-' || toString(rand(k + 2) % 4)), 0,
                      replaceAll(replaceAll(replaceAll(replaceAll(replaceAll({sql_string(template)},
                          'EVENT_ID', toString(id)), 'TIMESTAMP', toString(ts)), 'TRACE_ID', toString(trace)),
                          'EXC_TYPE', exc), 'EXC_MESSAGE', msg)
               FROM (
                   SELECT project_id, fingerprint, minute, least(sum(times), 100) AS keep,
                          'com.errdeck.volume.VolumeException' || toString(cityHash64(fingerprint) % 997) AS exc,
                          'volume error ' || substring(fingerprint, 1, 8) AS msg
                   FROM issue_stats_1m
                   WHERE project_id = {project} AND minute >= toDateTime({day_from}) AND minute < toDateTime({day_to})
                   GROUP BY project_id, fingerprint, minute
               )
               ARRAY JOIN range(keep) AS k
               ARRAY JOIN [minute + toIntervalMillisecond(rand(k) % 60000)] AS ts
               SETTINGS max_block_size = 4096, max_threads = 1, max_insert_threads = 1,
                        min_insert_block_size_rows = 16384, min_insert_block_size_bytes = 67108864""", timeout=3600)


def fill_issues(project):
    """지문마다 이슈 하나. 처음과 마지막 발생은 집계에서 읽는다. 상태는 미해결 70%, 해결 20%, 무시 10%."""
    csv = ch(f"SELECT fingerprint, toUnixTimestamp(min(minute)), toUnixTimestamp(max(minute)) FROM issue_stats_1m "
             f"WHERE project_id = {project} GROUP BY fingerprint FORMAT CSV")
    head = "CREATE TEMP TABLE fps (fingerprint CHAR(32), first_s BIGINT, last_s BIGINT);\nCOPY fps FROM STDIN WITH (FORMAT csv);\n"
    sql = f"""
        INSERT INTO issues (project_id, status, title, culprit, first_seen, last_seen, last_release)
        SELECT {project},
               CASE WHEN n % 10 < 7 THEN 'unresolved' WHEN n % 10 < 9 THEN 'resolved' ELSE 'ignored' END,
               'VolumeException: volume error ' || fingerprint,
               'com.errdeck.volume.Service.handle(Service.java:' || (n % 300) || ')',
               to_timestamp(first_s), to_timestamp(last_s), 'volume@1.0.0'
        FROM (SELECT *, row_number() OVER (ORDER BY fingerprint) AS n FROM fps) f;
        INSERT INTO issue_fingerprints (project_id, fingerprint, issue_id, rule_version)
        SELECT {project}, f.fingerprint, i.id, 1
        FROM fps f JOIN issues i ON i.project_id = {project} AND i.title = 'VolumeException: volume error ' || f.fingerprint;
        ANALYZE issues; ANALYZE issue_fingerprints;
    """
    result = subprocess.run(["docker", "compose", "exec", "-T", "postgres", "psql", "-U", "errdeck", "-v", "ON_ERROR_STOP=1",
                             "-f", "-"], cwd=ROOT, input=head + csv.strip() + "\n\\.\n" + sql, text=True, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    issues = int(psql(f"SELECT count(*) FROM issues WHERE project_id = {project}"))
    links = int(psql(f"SELECT count(*) FROM issue_fingerprints WHERE project_id = {project}"))
    if issues != links:
        raise RuntimeError(f"이슈 {issues} 와 지문 {links} 의 수가 다르다")
    return issues


ENDPOINTS = [f"{m} /api/{res}{suffix}" for res in ("orders", "items", "users", "carts", "payments", "reviews")
             for m, suffix in (("GET", ""), ("GET", "/{id}"), ("POST", ""), ("PUT", "/{id}"), ("DELETE", "/{id}"))]


def fill_transactions(project, now):
    """7일치 트랜잭션. 걸린 시간은 로그 정규 분포(중앙값 약 20ms), 스팬은 SQL 과 HTTP 를 섞어 2~14개."""
    names = "[" + ",".join(sql_string(e) for e in ENDPOINTS) + "]"
    start, span = window(now, 7)
    done = 0
    while done < TRANSACTIONS:
        n = min(CHUNK, TRANSACTIONS - done)
        ch(f"""INSERT INTO transactions (project_id, trace_id, span_id, parent_span_id, name, op, timestamp, received_at,
                                         duration_ms, status, partial, environment, release, span_ids, span_parent_ids,
                                         span_ops, span_descriptions, span_starts_ms, span_durations_ms, span_repeats)
               SELECT {project}, toFixedString(lower(hex(MD5(concat('trace-', toString(number + {done}))))), 32) AS trace,
                      toFixedString(substring(trace, 1, 16), 16), toFixedString('', 16),
                      {names}[1 + number % {len(ENDPOINTS)}], 'http.server',
                      toDateTime64({start} + rand(1) % {span}, 3) AS ts, ts + toIntervalMillisecond(rand(2) % 900),
                      toUInt32(exp(randNormal(3, 0.9))) AS dur, if(rand(3) % 100 < 2, 'internal_error', 'ok'), 0,
                      'production', 'volume@1.0.0',
                      arrayMap(j -> toFixedString(lower(hex(substring(MD5(concat(trace, toString(j))), 1, 8))), 16), range(spans)) AS ids,
                      arrayMap(j -> toFixedString(substring(trace, 1, 16), 16), range(spans)),
                      arrayMap(j -> if(j % 3 = 2, 'http.client', 'db.sql.query'), range(spans)),
                      arrayMap(j -> if(j % 3 = 2, 'GET http://inventory/api/stock/' || toString(j),
                                       'SELECT id, name, price FROM items WHERE id = ?'), range(spans)),
                      arrayMap(j -> toUInt32(dur * j / spans), range(spans)),
                      arrayMap(j -> toUInt32(dur / spans), range(spans)),
                      arrayMap(j -> toUInt32(if(number % 50 = 0 AND j = 0, 25, 1)), range(spans))
               FROM (SELECT number, 2 + rand(4) % 13 AS spans FROM numbers({n}))""")
        done += n
        r.log(f"트랜잭션 {done:,} / {TRANSACTIONS:,}")
    return done


def wait_merges(limit_s=1800, quiet=False):
    """넣은 뒤 병합이 잦아들 때까지. 병합 중에 재면 병합이 쓰는 CPU 가 조회 시간에 섞인다."""
    deadline = time.time() + limit_s
    while time.time() < deadline:
        merging = int(ch("SELECT count() FROM system.merges WHERE database = 'errdeck'"))
        parts = int(ch("SELECT max(c) FROM (SELECT count() c FROM system.parts WHERE database = 'errdeck' AND active "
                       "GROUP BY table, partition)"))
        if merging == 0 and parts <= 20:
            return
        if quiet and merging == 0:
            return
        r.log(f"병합 기다림: 진행 중 {merging}, 파티션당 최대 파트 {parts}")
        time.sleep(15)


# ------------------------------------------------------------------ 측정

def storage(project):
    rows = ch_json("SELECT table, sum(rows) AS rows, sum(data_compressed_bytes) AS compressed, "
                   "sum(data_uncompressed_bytes) AS uncompressed, count() AS parts FROM system.parts "
                   "WHERE database = 'errdeck' AND active AND table IN ('events', 'issue_stats_1m', 'transactions') GROUP BY table")
    for row in rows:
        row["ratio"] = round(int(row["uncompressed"]) / max(1, int(row["compressed"])), 1)
        row["compressed_mb"] = round(int(row["compressed"]) / 2**20, 1)
        row["uncompressed_mb"] = round(int(row["uncompressed"]) / 2**20, 1)
    project_rows = {t: int(ch(f"SELECT count() FROM {t} WHERE project_id = {project}"))
                    for t in ("events", "issue_stats_1m", "transactions")}
    received = int(ch(f"SELECT sum(times) FROM issue_stats_1m WHERE project_id = {project}"))
    payload = ch_json(f"SELECT avg(length(payload)) AS avg_bytes FROM events WHERE project_id = {project}")[0]
    pg = psql("SELECT pg_size_pretty(pg_total_relation_size('issues')) || ', ' || "
              "pg_size_pretty(pg_total_relation_size('issue_fingerprints'))")
    return {"tables": rows, "project_rows": project_rows, "received_events": received,
            "avg_payload_bytes": round(float(payload["avg_bytes"])), "postgres_issues_and_fingerprints": pg}


def query_log(since):
    """api 사용자가 낸 조회를 모양별로 묶는다. 조회 하나가 api 요청 하나와 같지는 않다(목록은 조회 2개, 상세는 3개)."""
    ch("SYSTEM FLUSH LOGS")
    return ch_json(f"""
        SELECT any(substring(replaceRegexpAll(query, '\\\\s+', ' '), 1, 140)) AS q, count() AS n,
               round(quantile(0.5)(query_duration_ms)) AS p50_ms, max(query_duration_ms) AS max_ms,
               round(avg(read_rows)) AS read_rows, round(avg(read_bytes) / 1048576, 1) AS read_mb,
               round(max(memory_usage) / 1048576, 1) AS max_memory_mb
        FROM system.query_log
        WHERE type = 'QueryFinish' AND event_time >= toDateTime({since}) AND user != 'errdeck'
          AND query_kind = 'Select' AND query NOT LIKE '%system.%'
        GROUP BY normalized_query_hash ORDER BY n DESC""")


def measure(project):
    r.api_token()
    psql("INSERT INTO system_members (system_id, user_id, role) SELECT p.system_id, u.id, 'VIEWER' FROM projects p, users u "
         f"WHERE p.id = {project} AND u.email = 'experiment@errdeck.local' ON CONFLICT DO NOTHING")
    token = r.api_login()
    # 가장 많이 난 이슈(장애가 난 이슈)와 평범한 이슈 하나.
    heavy_fp = ch(f"SELECT fingerprint FROM issue_stats_1m WHERE project_id = {project} GROUP BY fingerprint "
                  f"ORDER BY sum(times) DESC LIMIT 1")
    heavy = int(psql(f"SELECT issue_id FROM issue_fingerprints WHERE project_id = {project} AND fingerprint = '{heavy_fp}'"))
    plain = int(psql(f"SELECT f.issue_id FROM issue_fingerprints f WHERE f.project_id = {project} "
                     f"ORDER BY f.fingerprint OFFSET {ISSUES // 2} LIMIT 1"))
    trace = ch(f"SELECT trace_id FROM transactions WHERE project_id = {project} AND timestamp > now() - INTERVAL 3 DAY LIMIT 1")
    base = f"http://api:8081/api"
    cases = [
        ("이슈 목록 24시간, 최근순", f"{base}/projects/{project}/issues?period=24h&sort=recent"),
        ("이슈 목록 30일, 최근순", f"{base}/projects/{project}/issues?period=30d&sort=recent"),
        ("이슈 목록 30일, 미해결만", f"{base}/projects/{project}/issues?period=30d&sort=recent&status=unresolved"),
        ("이슈 목록 24시간, 횟수순", f"{base}/projects/{project}/issues?period=24h&sort=frequent"),
        ("이슈 목록 30일, 횟수순", f"{base}/projects/{project}/issues?period=30d&sort=frequent"),
        ("이슈 목록 30일, 사용자순", f"{base}/projects/{project}/issues?period=30d&sort=users"),
        ("이슈 상세 30일, 가장 많이 난 이슈", f"{base}/issues/{heavy}?period=30d"),
        ("이슈 상세 30일, 평범한 이슈", f"{base}/issues/{plain}?period=30d"),
        ("엔드포인트 표 7일", f"{base}/projects/{project}/performance/endpoints?period=7d"),
        ("느린 요청 24시간", f"{base}/projects/{project}/performance/transactions?period=24h"),
        ("추적 하나 조회", f"{base}/traces/{trace}"),
    ]
    rate, seconds = arg("rate", 5), arg("seconds", 30)
    out = {"heavy_issue_id": heavy, "plain_issue_id": plain, "trace_id": trace, "cases": {}}
    if "--sequential" in sys.argv:
        return sequential(cases, token, out)
    for name, url in cases:
        r.log(name)
        r.loadgen("http", f"--url={url}", f"--bearer={token}", "--rate=2", "--duration=5s", "--timeout=15s")  # 예열
        since = int(time.time())
        res, raw = r.loadgen("http", f"--url={url}", f"--bearer={token}", f"--rate={rate}", f"--duration={seconds}s",
                             "--max-in-flight=50", "--timeout=15s")
        res["clickhouse"] = query_log(since)
        out["cases"][name] = res
        r.log(json.dumps(res, ensure_ascii=False))
    # 가장 무거운 조회를 동시 조회 상한 너머로.
    for qps in (10, 20):
        name = f"이슈 목록 30일, 횟수순, 초당 {qps}"
        r.log(name)
        url = f"{base}/projects/{project}/issues?period=30d&sort=frequent"
        since = int(time.time())
        ch0 = r.cpu_stat("clickhouse")
        res, _ = r.loadgen("http", f"--url={url}", f"--bearer={token}", f"--rate={qps}", f"--duration={seconds}s",
                           "--max-in-flight=200", "--timeout=15s")
        ch1 = r.cpu_stat("clickhouse")
        res["clickhouse_cpu_cores"] = round((ch1["usage_usec"] - ch0["usage_usec"]) / 1e6 / seconds, 2)
        res["clickhouse"] = query_log(since)
        out["cases"][name] = res
        r.log(json.dumps(res, ensure_ascii=False))
    return out


def sequential(cases, token, out, runs=10):
    """한 번에 하나씩 보낸 단건 응답 시간. 초당 5번에서는 무거운 조회가 동시 8개 상한에 쌓여 대기 시간이 섞이므로,
    조회 하나의 값은 따로 잰다. 호스트에서 api 의 공개 포트로 보낸다."""
    import urllib.error
    import urllib.request
    for name, url in cases:
        url = url.replace("http://api:8081", r.API)
        times, codes = [], {}
        for i in range(2 + runs):
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            t = time.perf_counter()
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    resp.read()
                    code = resp.status
            except urllib.error.HTTPError as e:
                code = e.code
            ms = (time.perf_counter() - t) * 1000
            if i >= 2:  # 앞 2번은 예열
                times.append(ms)
                codes[str(code)] = codes.get(str(code), 0) + 1
        times.sort()
        res = {"codes": codes, "p50": round(times[len(times) // 2], 1), "max": round(times[-1], 1),
               "min": round(times[0], 1)}
        out["cases"][name] = res
        r.log(f"{name} {json.dumps(res, ensure_ascii=False)}")
    return out


def main():
    commit = r.sh(["git", "rev-parse", "--short", "HEAD"]).strip()
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"volume 시작 {started} 커밋 {commit}", flush=True)
    r.up({})
    project = project_id()
    result = {"experiment": "volume", "commit": commit, "started": started, "project": project,
              "params": {"events": EVENTS, "issues": ISSUES, "transactions": TRANSACTIONS}}
    if not SKIP_FILL:
        result["fill"] = {}
        if RAW_FROM == 1:
            clear(project)
            now = int(time.time())
            (ROOT / "scripts/experiments/.run").mkdir(parents=True, exist_ok=True)
            (ROOT / "scripts/experiments/.run/volume-now").write_text(str(now))
            t0 = time.time()
            result["fill"]["events_received"] = fill_counts(project, now)
            result["fill"]["counts_s"] = round(time.time() - t0)
        else:
            # 이어서 넣을 때는 처음 실행의 기준 시각을 써야 날짜 구간이 맞는다.
            now = int((ROOT / "scripts/experiments/.run/volume-now").read_text())
        t1 = time.time()
        result["fill"]["raw_events"] = fill_events(project, now, RAW_FROM)
        result["fill"]["raw_s"] = round(time.time() - t1)
        result["fill"]["issues"] = fill_issues(project)
        t2 = time.time()
        result["fill"]["transactions"] = fill_transactions(project, now)
        result["fill"]["transactions_s"] = round(time.time() - t2)
        r.log(json.dumps(result["fill"], ensure_ascii=False))
    wait_merges()
    result["storage"] = storage(project)
    r.log(json.dumps(result["storage"], ensure_ascii=False))
    result["measure"] = measure(project)
    r.RUN.mkdir(parents=True, exist_ok=True)
    suffix = "-sequential" if "--sequential" in sys.argv else ""
    path = r.RUN / f"volume{suffix}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"결과: {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
