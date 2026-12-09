package com.errdeck.api.out.clickhouse;

import static org.assertj.core.api.Assertions.assertThat;

import com.errdeck.api.app.EventStats.Counts;
import com.errdeck.api.support.TestInfra;
import java.net.URI;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.time.ZoneOffset;
import java.time.temporal.ChronoUnit;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Random;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.TestInstance;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;

/**
 * 굵은 집계(시간, 일 단위)를 거친 횟수와 사용자 수가 분 단위 집계만 읽은 것과 같은지 본다(ADR 0014, 63 이슈).
 * 경계 시각 전의 건수는 옮기기로, 뒤의 건수는 구체화 뷰로 들어간다. 둘 다 섞인 기간을 여러 모양으로 자른다.
 */
@SpringBootTest
@TestInstance(TestInstance.Lifecycle.PER_CLASS)
class IssueStatsRollupsTest extends TestInfra {

    private static final long PROJECT = 777;
    private static final int FINGERPRINTS = 40;

    @Autowired
    ClickHouseReader reader;

    private final ClickHouseHttp admin = new ClickHouseHttp(URI.create(clickHouseUrl()), "errdeck", "errdeck", Duration.ofMinutes(1));
    private Instant cutoff;
    private IssueStatsRollups rollups;

    @BeforeAll
    void 경계_시각_앞뒤로_건수를_넣고_옮긴다() {
        cutoff = new IssueStatsRollups(admin, "errdeck", Duration.ofMinutes(10), Clock.systemUTC()).cutoff();
        // 경계 3일 전부터 2일 뒤까지 4,000줄. 지문마다 사용자 몇 명이 겹쳐 나고, 일부는 사용자가 없다(0).
        Random random = new Random(63);
        List<String> rows = new ArrayList<>();
        for (int i = 0; i < 4_000; i++) {
            Instant at = cutoff.minus(Duration.ofDays(3)).plusMillis((long) (random.nextDouble() * Duration.ofDays(5).toMillis()));
            int fingerprint = (int) Math.floor(Math.pow(random.nextDouble(), 2) * FINGERPRINTS);
            long user = random.nextInt(10) == 0 ? 0 : 1 + random.nextInt(300);
            rows.add("(%d, '%s', '%s', %d, %d)".formatted(PROJECT, fingerprint(fingerprint),
                    at.atOffset(ZoneOffset.UTC).toLocalDateTime().toString().replace('T', ' '), 1 + random.nextInt(5), user));
        }
        admin.execute("errdeck", "INSERT INTO event_ticks (project_id, fingerprint, timestamp, count, user_hash) VALUES "
                + String.join(",", rows));
        rollups = new IssueStatsRollups(admin, "errdeck", Duration.ofMinutes(10),
                Clock.fixed(cutoff.plus(Duration.ofMinutes(11)), ZoneOffset.UTC));
        assertThat(rollups.backfillIfDue()).isTrue();
    }

    @Test
    void 경계_전에는_옮기지_않는다() {
        IssueStatsRollups early = new IssueStatsRollups(admin, "errdeck", Duration.ofMinutes(10),
                Clock.fixed(cutoff.plus(Duration.ofMinutes(9)), ZoneOffset.UTC));
        // 위에서 이미 옮겼으므로 다시 옮기지 않는다는 것과, 아직 때가 아니라는 것 모두 false 다.
        assertThat(early.backfillIfDue()).isFalse();
    }

    @Test
    void 여러_모양의_기간에서_횟수와_사용자_수가_분_단위와_같다() {
        ClickHouseEventStats minuteOnly = new ClickHouseEventStats(reader, () -> false);
        ClickHouseEventStats segmented = new ClickHouseEventStats(reader, () -> true);
        Instant end = cutoff.plus(Duration.ofDays(2));
        List<Instant[]> windows = List.of(
                window(end.minus(Duration.ofDays(30)), end),
                window(cutoff.minus(Duration.ofDays(2)).plusSeconds(330), cutoff.plus(Duration.ofHours(3)).plusSeconds(1_234)),
                window(cutoff.minus(Duration.ofHours(24)).plusSeconds(61), cutoff.plus(Duration.ofMinutes(37))),
                window(cutoff.minus(Duration.ofDays(1)).truncatedTo(ChronoUnit.DAYS), cutoff.plus(Duration.ofDays(1)).truncatedTo(ChronoUnit.DAYS)),
                window(cutoff.plus(Duration.ofHours(5)).plusSeconds(17), cutoff.plus(Duration.ofHours(6)).plusSeconds(3)),
                window(cutoff.minus(Duration.ofDays(3)), cutoff));
        List<String> all = new ArrayList<>();
        for (int i = 0; i < FINGERPRINTS; i++) {
            all.add(fingerprint(i));
        }
        for (Instant[] w : windows) {
            Map<String, Counts> expected = minuteOnly.counts(PROJECT, all, w[0], w[1]);
            assertThat(expected).as("기간 %s ~ %s 에 건수가 있어야 비교가 된다", w[0], w[1]).isNotEmpty();
            assertThat(segmented.counts(PROJECT, all, w[0], w[1])).as("기간 %s ~ %s", w[0], w[1]).isEqualTo(expected);
            for (boolean byUsers : List.of(false, true)) {
                assertThat(segmented.topFingerprints(PROJECT, w[0], w[1], byUsers, 100))
                        .as("기간 %s ~ %s 순위(사용자순 %s)", w[0], w[1], byUsers)
                        .containsExactlyInAnyOrderElementsOf(minuteOnly.topFingerprints(PROJECT, w[0], w[1], byUsers, 100));
            }
        }
    }

    @Test
    void 기간_전체의_횟수_합계가_넣은_건수와_같다() {
        String inserted = admin.execute("errdeck", "SELECT sum(times) FROM issue_stats_1m WHERE project_id = " + PROJECT).strip();
        long segmented = new ClickHouseEventStats(reader, () -> true)
                .counts(PROJECT, allFingerprints(), cutoff.minus(Duration.ofDays(3)).minusSeconds(60), cutoff.plus(Duration.ofDays(2)).plusSeconds(60))
                .values().stream().mapToLong(Counts::times).sum();

        assertThat(segmented).isEqualTo(Long.parseLong(inserted));
    }

    private static List<String> allFingerprints() {
        List<String> all = new ArrayList<>();
        for (int i = 0; i < FINGERPRINTS; i++) {
            all.add(fingerprint(i));
        }
        return all;
    }

    private static Instant[] window(Instant from, Instant to) {
        return new Instant[] {from, to};
    }

    private static String fingerprint(int n) {
        return "%032x".formatted(n + 0xabc000);
    }
}
