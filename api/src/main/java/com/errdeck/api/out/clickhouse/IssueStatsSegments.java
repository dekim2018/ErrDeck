package com.errdeck.api.out.clickhouse;

import com.errdeck.api.app.query.ScopedQuery.Segment;
import java.time.Instant;
import java.time.temporal.ChronoUnit;
import java.util.ArrayList;
import java.util.List;

/**
 * 건수 조회의 기간을 집계 굵기별 구간으로 나눈다(ADR 0014). 온전한 날은 일 단위, 그 양 끝의 온전한 시간은 시간 단위,
 * 1시간이 안 되는 끝부분은 분 단위에서 읽는다. 구간은 겹치지 않고 빈틈 없이 처음 기간을 덮는다.
 *
 * <p>날과 시간의 경계는 UTC 다. 집계 테이블의 {@code toDate}, {@code toStartOfHour} 가 서버 시간대(UTC)로 자르기 때문이다.
 */
final class IssueStatsSegments {

    static final String MINUTE_TABLE = "issue_stats_1m";
    static final String HOUR_TABLE = "issue_stats_1h";
    static final String DAY_TABLE = "issue_stats_1d";

    private IssueStatsSegments() {
    }

    static List<Segment> split(Instant from, Instant to) {
        Instant hourFrom = ceil(from, ChronoUnit.HOURS);
        Instant hourTo = to.truncatedTo(ChronoUnit.HOURS);
        if (!hourFrom.isBefore(hourTo)) {
            return List.of(minute(from, to));
        }
        List<Segment> segments = new ArrayList<>();
        if (from.isBefore(hourFrom)) {
            segments.add(minute(from, hourFrom));
        }
        Instant dayFrom = ceil(hourFrom, ChronoUnit.DAYS);
        Instant dayTo = hourTo.truncatedTo(ChronoUnit.DAYS);
        if (dayFrom.isBefore(dayTo)) {
            if (hourFrom.isBefore(dayFrom)) {
                segments.add(new Segment(HOUR_TABLE, "hour", hourFrom, dayFrom));
            }
            segments.add(new Segment(DAY_TABLE, "day", dayFrom, dayTo));
            if (dayTo.isBefore(hourTo)) {
                segments.add(new Segment(HOUR_TABLE, "hour", dayTo, hourTo));
            }
        } else {
            segments.add(new Segment(HOUR_TABLE, "hour", hourFrom, hourTo));
        }
        if (hourTo.isBefore(to)) {
            segments.add(minute(hourTo, to));
        }
        return segments;
    }

    private static Segment minute(Instant from, Instant to) {
        return new Segment(MINUTE_TABLE, "minute", from, to);
    }

    private static Instant ceil(Instant instant, ChronoUnit unit) {
        Instant floor = instant.truncatedTo(unit);
        return floor.equals(instant) ? floor : floor.plus(1, unit);
    }
}
