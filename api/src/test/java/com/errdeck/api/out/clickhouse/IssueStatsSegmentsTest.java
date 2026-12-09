package com.errdeck.api.out.clickhouse;

import static org.assertj.core.api.Assertions.assertThat;

import com.errdeck.api.app.query.ScopedQuery.Segment;
import java.time.Duration;
import java.time.Instant;
import java.util.List;
import org.junit.jupiter.api.Test;

class IssueStatsSegmentsTest {

    @Test
    void 삼십일은_양_끝의_분과_시간_사이에_온전한_날을_둔다() {
        Instant to = Instant.parse("2026-12-10T05:37:12Z");
        Instant from = to.minus(Duration.ofDays(30));

        assertThat(IssueStatsSegments.split(from, to)).containsExactly(
                new Segment("issue_stats_1m", "minute", from, Instant.parse("2026-11-10T06:00:00Z")),
                new Segment("issue_stats_1h", "hour", Instant.parse("2026-11-10T06:00:00Z"), Instant.parse("2026-11-11T00:00:00Z")),
                new Segment("issue_stats_1d", "day", Instant.parse("2026-11-11T00:00:00Z"), Instant.parse("2026-12-10T00:00:00Z")),
                new Segment("issue_stats_1h", "hour", Instant.parse("2026-12-10T00:00:00Z"), Instant.parse("2026-12-10T05:00:00Z")),
                new Segment("issue_stats_1m", "minute", Instant.parse("2026-12-10T05:00:00Z"), to));
    }

    @Test
    void 온전한_날이_없으면_시간과_분만_쓴다() {
        Instant to = Instant.parse("2026-12-10T05:37:12Z");
        Instant from = to.minus(Duration.ofHours(24));

        assertThat(IssueStatsSegments.split(from, to)).extracting(Segment::table)
                .containsExactly("issue_stats_1m", "issue_stats_1h", "issue_stats_1m");
    }

    @Test
    void 온전한_시간이_없으면_분_단위_하나다() {
        Instant from = Instant.parse("2026-12-10T05:01:00Z");
        Instant to = Instant.parse("2026-12-10T05:59:00Z");

        assertThat(IssueStatsSegments.split(from, to)).containsExactly(new Segment("issue_stats_1m", "minute", from, to));
    }

    @Test
    void 경계에_딱_맞으면_분_단위_구간을_두지_않는다() {
        Instant from = Instant.parse("2026-11-01T00:00:00Z");
        Instant to = Instant.parse("2026-11-03T00:00:00Z");

        assertThat(IssueStatsSegments.split(from, to)).containsExactly(new Segment("issue_stats_1d", "day", from, to));
    }

    @Test
    void 구간은_겹치지_않고_빈틈_없이_처음_기간을_덮는다() {
        Instant to = Instant.parse("2026-12-10T23:59:59.999Z");
        for (Duration length : List.of(Duration.ofMinutes(5), Duration.ofHours(1), Duration.ofHours(25), Duration.ofDays(7),
                Duration.ofDays(30).minusMillis(1))) {
            List<Segment> segments = IssueStatsSegments.split(to.minus(length), to);
            assertThat(segments.getFirst().from()).isEqualTo(to.minus(length));
            assertThat(segments.getLast().to()).isEqualTo(to);
            for (int i = 1; i < segments.size(); i++) {
                assertThat(segments.get(i).from()).isEqualTo(segments.get(i - 1).to());
            }
        }
    }
}
