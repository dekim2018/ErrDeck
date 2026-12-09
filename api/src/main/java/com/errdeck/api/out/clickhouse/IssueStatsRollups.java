package com.errdeck.api.out.clickhouse;

import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * 시간 단위, 일 단위 집계(010 스키마, ADR 0014)를 이미 쌓인 분 단위 집계로 채우고, 다 채웠는지 알려 준다.
 *
 * <p>경계 시각 이후의 건수는 구체화 뷰가 넣는다. 경계 시각 전의 건수는 경계 시각이 지나고 {@code delay} 를 더 기다린 뒤
 * 분 단위 집계에서 한 번 옮긴다. 기다리는 것은 경계 직전에 난 이벤트가 대기열을 지나 분 단위 집계에 들어올 시간을 주려는
 * 것이다. 그보다 늦게 들어온 경계 전의 건수는 굵은 집계에 빠진다(ADR 0014 의 감수하는 것).
 *
 * <p>옮기기는 빈 테이블(_backfill)에 다 만든 뒤 파티션째 붙인다. 붙이기는 파티션마다 한 번에 일어나므로 반쯤 옮긴 파티션이
 * 조회에 보이지 않는다. 붙인 파티션은 상태 테이블에 남겨 다시 돌 때 두 번 붙이지 않는다.
 *
 * <p>다 옮기기 전에는 {@link #ready()} 가 false 이고 조회는 지금처럼 분 단위 집계만 읽는다.
 */
public class IssueStatsRollups {

    private static final Logger log = LoggerFactory.getLogger(IssueStatsRollups.class);
    private static final Duration READY_CACHE = Duration.ofMinutes(1);

    private record Rollup(String table, String timeColumn, String bucket) {
    }

    private static final List<Rollup> ROLLUPS = List.of(
            new Rollup("issue_stats_1h", "hour", "toStartOfHour(minute)"),
            new Rollup("issue_stats_1d", "day", "toDate(minute)"));

    private final ClickHouseHttp admin;
    private final String database;
    private final Duration delay;
    private final Clock clock;
    private volatile boolean ready;
    private volatile Instant checkedAt = Instant.EPOCH;

    /**
     * @param admin 쓰기 권한이 있는 관리 사용자. 옮기기는 수십 초 걸리므로 조회와 다른, 긴 제한 시간을 준다
     */
    public IssueStatsRollups(ClickHouseHttp admin, String database, Duration delay, Clock clock) {
        this.admin = admin;
        this.database = database;
        this.delay = delay;
        this.clock = clock;
    }

    /** 굵은 집계를 읽어도 되는지. 한 번 true 가 되면 다시 묻지 않고, false 인 동안은 1분에 한 번만 묻는다. */
    public boolean ready() {
        if (ready) {
            return true;
        }
        Instant now = clock.instant();
        if (Duration.between(checkedAt, now).compareTo(READY_CACHE) >= 0) {
            checkedAt = now;
            try {
                ready = hasStep("backfilled");
            } catch (ClickHouseException e) {
                log.warn("굵은 집계의 상태를 읽지 못해 분 단위 집계를 읽는다: {}", e.getMessage());
            }
        }
        return ready;
    }

    /** 옮길 때가 되었고 아직 옮기지 않았으면 옮긴다. @return 이번 호출로 옮기기를 끝냈는지 */
    public boolean backfillIfDue() {
        if (hasStep("backfilled")) {
            ready = true;
            return false;
        }
        Instant cutoff = cutoff();
        if (clock.instant().isBefore(cutoff.plus(delay))) {
            return false;
        }
        long started = System.nanoTime();
        for (Rollup rollup : ROLLUPS) {
            backfill(rollup, cutoff);
        }
        admin.execute(database, "INSERT INTO issue_stats_rollup_state (step, cutoff) VALUES ('backfilled', toDateTime("
                + cutoff.getEpochSecond() + "))");
        ready = true;
        log.info("굵은 집계에 경계 시각({}) 전의 건수를 옮겼다. {}ms", cutoff, (System.nanoTime() - started) / 1_000_000);
        return true;
    }

    Instant cutoff() {
        String value = admin.execute(database,
                "SELECT toUnixTimestamp(min(cutoff)) FROM issue_stats_rollup_state WHERE step = 'cutoff' FORMAT TabSeparated").strip();
        return Instant.ofEpochSecond(Long.parseLong(value));
    }

    private void backfill(Rollup rollup, Instant cutoff) {
        String staging = rollup.table() + "_backfill";
        List<String> pending = new ArrayList<>();
        // 이미 붙인 파티션이 있으면 앞서 돌다 멈춘 것이다. 남은 파티션만 다시 만든다.
        for (String month : months(cutoff)) {
            if (!hasStep("attached:" + rollup.table() + ":" + month)) {
                pending.add(month);
            }
        }
        for (String month : pending) {
            admin.execute(database, "TRUNCATE TABLE " + staging);
            // 한 달씩 만들어 GROUP BY 의 메모리를 묶는다.
            admin.execute(database, "INSERT INTO " + staging + " SELECT project_id, fingerprint, " + rollup.bucket() + " AS "
                    + rollup.timeColumn() + ", sum(times), uniqMergeState(users) FROM issue_stats_1m"
                    + " WHERE toYYYYMM(minute) = " + month + " AND minute < toDateTime(" + cutoff.getEpochSecond() + ")"
                    + " GROUP BY project_id, fingerprint, " + rollup.timeColumn());
            admin.execute(database, "ALTER TABLE " + rollup.table() + " ATTACH PARTITION " + month + " FROM " + staging);
            admin.execute(database, "INSERT INTO issue_stats_rollup_state (step, cutoff) VALUES ('attached:" + rollup.table() + ":"
                    + month + "', toDateTime(" + cutoff.getEpochSecond() + "))");
        }
        admin.execute(database, "TRUNCATE TABLE " + staging);
    }

    /** 경계 시각 전의 분 단위 집계가 있는 달들(YYYYMM). */
    private List<String> months(Instant cutoff) {
        String body = admin.execute(database, "SELECT DISTINCT toYYYYMM(minute) AS m FROM issue_stats_1m WHERE minute < toDateTime("
                + cutoff.getEpochSecond() + ") ORDER BY m FORMAT TabSeparated");
        return body.lines().map(String::strip).filter(line -> !line.isEmpty()).toList();
    }

    private boolean hasStep(String step) {
        return !"0".equals(admin.execute(database,
                "SELECT count() FROM issue_stats_rollup_state WHERE step = {step:String} FORMAT TabSeparated",
                java.util.Map.of("step", step)).strip());
    }
}
