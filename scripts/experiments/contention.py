#!/usr/bin/env python3
"""무거운 조회가 몰릴 때 가벼운 조회가 버티는가, 그리고 503 은 어디서 나는가(64 이슈).

    python3 scripts/experiments/contention.py [--seconds=60]

#61 에서 넣어 둔 대용량 프로젝트(slug volume)를 그대로 쓴다. 데이터가 없으면 멈춘다(volume.py 로 먼저 넣는다).

실험 세 가지
  light   24시간 최근순 이슈 목록만 초당 5번. 아래 mixed 의 비교 기준
  mixed   30일 횟수순 이슈 목록 초당 20번 + 24시간 최근순 초당 5번을 같이
  recent  30일 최근순 이슈 목록 초당 5번(#61 에서 150번 중 34번이 503 이었던 조건)

loadgen 대신 이 스크립트가 직접 요청을 보낸다. 요청마다 응답 코드와 시간을 남겨, 같은 시간에 잰 ClickHouse 쪽 값과
맞춰 보기 위해서다. 요청은 정해진 간격으로 보내고 앞 요청을 기다리지 않는다(열린 부하, loadgen 과 같음). 호스트에서
api 의 공개 포트(18081)로 보내므로 도커의 포트 전달 시간이 더해진다. 실험끼리 비교할 때는 모두 같은 길이다.

503 의 출처 나누기
  - api 의 503 은 두 곳에서 난다. ClickHouse 동시 조회 상한(8개)에서 0.5초 안에 자리를 못 얻을 때와,
    PostgreSQL 커넥션을 2초 안에 못 얻을 때(CHOICES 17-7). 응답 본문은 같으므로 api 지표의
    hikaricp_connections_timeout_total 증가분으로 PostgreSQL 쪽을 세고 나머지를 ClickHouse 상한 쪽으로 본다.
  - ClickHouse 안에서 실행 제한(10초)을 넘긴 조회는 api 에서 500 이 된다. query_log 의 예외로 센다.
  - 0.2초마다 ClickHouse 의 system.processes 에서 api 사용자의 실행 중 조회 수를 센다. 8 에 붙어 있으면 상한이 찬 것이다.
  - ClickHouse 컨테이너의 cgroup cpu.stat 으로 CPU 사용과 상한(2코어)에 걸려 멈춘 구간의 비율을 잰다.
"""
import json
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import resources as r  # noqa: E402

ROOT = r.ROOT
CLICKHOUSE_HTTP = "http://localhost:18123/?database=errdeck"
API_USER = "errdeck_api"


def arg(name, default):
    for a in sys.argv[1:]:
        if a.startswith(f"--{name}="):
            return type(default)(a.split("=", 1)[1])
    return default


SECONDS = arg("seconds", 60)


def ch(query):
    req = urllib.request.Request(CLICKHOUSE_HTTP, query.encode(), {"X-ClickHouse-User": "errdeck", "X-ClickHouse-Key": "errdeck"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode().strip()


def ch_json(query):
    return [json.loads(line) for line in ch(query + " FORMAT JSONEachRow").splitlines() if line]


def psql(sql):
    return r.sh(["docker", "compose", "exec", "-T", "postgres", "psql", "-U", "errdeck", "-At", "-c", sql]).strip()


def api_counter(name):
    metrics = r.scrape("api")
    return sum(v for (n, _labels), v in metrics.items() if n == name) if isinstance(metrics, dict) else None


# ------------------------------------------------------------------ 부하

class OpenLoop:
    """간격마다 요청 하나를 띄운다. 동시에 떠 있는 요청은 200개까지(넘으면 보내지 않고 센다)."""

    def __init__(self, name, url, rate, seconds, token):
        self.name, self.url, self.rate, self.seconds, self.token = name, url, rate, seconds, token
        self.results = []
        self.skipped = 0
        self.lock = threading.Lock()
        self.inflight = threading.Semaphore(200)

    def one(self, sent_at):
        req = urllib.request.Request(self.url, headers={"Authorization": f"Bearer {self.token}"})
        t = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()
                code = resp.status
        except urllib.error.HTTPError as e:
            e.read()
            code = e.code
        except Exception as e:  # noqa: BLE001  연결 실패도 결과로 센다
            code = type(e).__name__
        ms = (time.perf_counter() - t) * 1000
        with self.lock:
            self.results.append((sent_at, code, ms))
        self.inflight.release()

    def run(self, pool):
        start = time.perf_counter()
        for i in range(int(self.rate * self.seconds)):
            due = start + i / self.rate
            delay = due - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            if not self.inflight.acquire(blocking=False):
                self.skipped += 1
                continue
            pool.submit(self.one, time.time())

    def summary(self):
        codes = {}
        for _, code, _ in self.results:
            codes[str(code)] = codes.get(str(code), 0) + 1
        out = {"url": self.url, "rate": self.rate, "seconds": self.seconds, "sent": len(self.results), "skipped": self.skipped,
               "codes": codes}
        for label, pick in (("all", lambda c: True), ("200", lambda c: c == 200), ("503", lambda c: c == 503),
                            ("500", lambda c: c == 500)):
            ms = sorted(m for _, c, m in self.results if pick(c))
            if ms:
                out[f"{label}_ms"] = {"p50": round(ms[len(ms) // 2], 1), "p99": round(ms[min(len(ms) - 1, int(len(ms) * 0.99))], 1),
                                      "max": round(ms[-1], 1), "min": round(ms[0], 1), "n": len(ms)}
        return out


class Sampler(threading.Thread):
    """0.2초마다 ClickHouse 에서 실행 중인 api 사용자의 조회 수와 병합 수."""

    def __init__(self):
        super().__init__(daemon=True)
        self.stop = threading.Event()
        self.samples = []

    def run(self):
        while not self.stop.is_set():
            try:
                row = ch(f"SELECT (SELECT count() FROM system.processes WHERE user = '{API_USER}'), "
                         "(SELECT count() FROM system.merges) FORMAT TSV").split("\t")
                self.samples.append((int(row[0]), int(row[1])))
            except Exception:  # noqa: BLE001  표본 하나를 놓쳐도 계속 잰다
                pass
            self.stop.wait(0.2)

    def summary(self):
        running = [s[0] for s in self.samples]
        merges = [s[1] for s in self.samples]
        if not running:
            return None
        return {"samples": len(running), "running_max": max(running), "running_mean": round(statistics.mean(running), 2),
                "running_at_8_ratio": round(sum(1 for x in running if x >= 8) / len(running), 3),
                "running_hist": {str(k): running.count(k) for k in sorted(set(running))},
                "merges_max": max(merges), "merges_mean": round(statistics.mean(merges), 2)}


def query_log(since, until):
    ch("SYSTEM FLUSH LOGS")
    where = (f"event_time >= toDateTime({int(since)}) AND event_time <= toDateTime({int(until) + 2}) "
             f"AND user = '{API_USER}' AND query_kind = 'Select'")
    shapes = ch_json(f"""
        SELECT any(substring(replaceRegexpAll(query, '\\\\s+', ' '), 1, 120)) AS q, count() AS n,
               countIf(type = 'QueryFinish') AS finished, countIf(type != 'QueryFinish') AS failed,
               groupUniqArrayIf(exception_code, type != 'QueryFinish') AS exception_codes,
               quantileExactIf(0.5)(query_duration_ms, type = 'QueryFinish') AS p50_ms,
               quantileExactIf(0.99)(query_duration_ms, type = 'QueryFinish') AS p99_ms,
               maxIf(query_duration_ms, type = 'QueryFinish') AS max_ms,
               round(avgIf(read_rows, type = 'QueryFinish')) AS read_rows,
               round(avgIf(read_bytes, type = 'QueryFinish') / 1048576, 1) AS read_mb,
               round(maxIf(memory_usage, type = 'QueryFinish') / 1048576, 1) AS max_memory_mb,
               -- 조회 하나가 쓴 CPU 시간과, 돌 차례를 기다린 시간(CPU 상한에 걸리면 늘어난다)
               round(avgIf(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds'],
                           type = 'QueryFinish') / 1000) AS cpu_ms,
               round(avgIf(ProfileEvents['OSCPUWaitMicroseconds'], type = 'QueryFinish') / 1000) AS cpu_wait_ms
        FROM system.query_log WHERE {where} AND type != 'QueryStart'
        GROUP BY normalized_query_hash ORDER BY n DESC""")
    return shapes


def run(loads):
    """loads: [OpenLoop]. 같이 띄우고 끝나면 요약."""
    before_hikari = api_counter("hikaricp_connections_timeout_total")
    cpu0 = r.cpu_stat("clickhouse")
    sampler = Sampler()
    sampler.start()
    since = time.time()
    with ThreadPoolExecutor(max_workers=400) as pool:
        threads = [threading.Thread(target=load.run, args=(pool,)) for load in loads]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    until = time.time()
    sampler.stop.set()
    sampler.join()
    cpu1 = r.cpu_stat("clickhouse")
    after_hikari = api_counter("hikaricp_connections_timeout_total")
    wall = until - since
    return {
        "loads": {load.name: load.summary() for load in loads},
        "postgres_connection_timeouts": None if before_hikari is None else after_hikari - before_hikari,
        "clickhouse_cpu_cores": round((cpu1["usage_usec"] - cpu0["usage_usec"]) / 1e6 / wall, 2),
        "clickhouse_throttled_periods_ratio": round((cpu1["nr_throttled"] - cpu0["nr_throttled"])
                                                    / max(1, cpu1["nr_periods"] - cpu0["nr_periods"]), 3),
        "clickhouse_throttled_s": round((cpu1["throttled_usec"] - cpu0["throttled_usec"]) / 1e6, 1),
        "clickhouse_running": sampler.summary(),
        "query_log": query_log(since, until),
        "wall_s": round(wall, 1),
    }


def main():
    commit = r.sh(["git", "rev-parse", "--short", "HEAD"]).strip()
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"contention 시작 {started} 커밋 {commit}", flush=True)
    project = psql("SELECT id FROM projects WHERE slug = 'volume'")
    if not project or int(ch(f"SELECT count() FROM issue_stats_1m WHERE project_id = {project}") or 0) == 0:
        print("대용량 프로젝트의 데이터가 없다. volume.py 로 먼저 넣는다.")
        sys.exit(1)
    project = int(project)
    r.api_token()
    psql("INSERT INTO system_members (system_id, user_id, role) SELECT p.system_id, u.id, 'VIEWER' FROM projects p, users u "
         f"WHERE p.id = {project} AND u.email = 'experiment@errdeck.local' ON CONFLICT DO NOTHING")
    token = r.api_login()
    base = f"{r.API}/api/projects/{project}/issues"
    light = f"{base}?period=24h&sort=recent"
    heavy = f"{base}?period=30d&sort=frequent"
    recent30 = f"{base}?period=30d&sort=recent"
    # 예열: 세 조회를 몇 번씩. 결과는 쓰지 않는다.
    for url in (light, recent30, light):
        run([OpenLoop("예열", url, 2, 5, token)])
    out = {"experiment": "contention", "commit": commit, "started": started, "project": project, "seconds": SECONDS}
    plan = [
        ("light", lambda: [OpenLoop("24시간 최근순 초당 5", light, 5, SECONDS, token)]),
        ("mixed", lambda: [OpenLoop("24시간 최근순 초당 5", light, 5, SECONDS, token),
                           OpenLoop("30일 횟수순 초당 20", heavy, 20, SECONDS, token)]),
        ("light-again", lambda: [OpenLoop("24시간 최근순 초당 5", light, 5, SECONDS, token)]),
        ("recent", lambda: [OpenLoop("30일 최근순 초당 5", recent30, 5, SECONDS, token)]),
    ]
    only = [a for a in sys.argv[1:] if not a.startswith("--")]
    for name, loads in plan:
        if only and name not in only:
            continue
        # 앞 실험의 조회가 ClickHouse 에 남아 있으면 기다린다(실행 제한 10초).
        deadline = time.time() + 30
        while time.time() < deadline and int(ch(f"SELECT count() FROM system.processes WHERE user = '{API_USER}'")) > 0:
            time.sleep(1)
        r.log(name)
        out[name] = run(loads())
        r.log(json.dumps({k: v for k, v in out[name].items() if k != "query_log"}, ensure_ascii=False))
    r.RUN.mkdir(parents=True, exist_ok=True)
    path = r.RUN / f"contention-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"결과: {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
