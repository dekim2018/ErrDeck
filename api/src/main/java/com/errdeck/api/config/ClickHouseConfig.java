package com.errdeck.api.config;

import com.errdeck.api.out.clickhouse.ClickHouseHttp;
import com.errdeck.api.out.clickhouse.ClickHouseMigrator;
import java.util.Map;
import org.springframework.boot.ApplicationRunner;
import org.springframework.boot.autoconfigure.condition.ConditionalOnBooleanProperty;
import org.springframework.boot.context.properties.EnableConfigurationProperties;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

@Configuration
@EnableConfigurationProperties(ClickHouseProperties.class)
public class ClickHouseConfig {

    @Bean
    ClickHouseMigrator clickHouseMigrator(ClickHouseProperties properties) {
        ClickHouseHttp admin = new ClickHouseHttp(properties.url(), properties.user(), properties.password(), properties.timeout());
        return new ClickHouseMigrator(admin, properties.database(), Map.of(
                "worker_user", properties.workerUser(),
                "worker_password", properties.workerPassword(),
                "api_user", properties.apiUser(),
                "api_password", properties.apiPassword(),
                // 굵은 집계의 경계 시각(010). 처음 적용할 때의 다음 정각. 그 뒤에는 상태 테이블의 값이 남는다.
                "rollup_cutoff", Long.toString(java.time.Instant.now().truncatedTo(java.time.temporal.ChronoUnit.HOURS)
                        .plus(java.time.Duration.ofHours(1)).getEpochSecond())));
    }

    @Bean
    com.errdeck.api.out.clickhouse.IssueStatsRollups issueStatsRollups(ClickHouseProperties properties) {
        ClickHouseHttp admin = new ClickHouseHttp(properties.url(), properties.user(), properties.password(),
                properties.rollupBackfillTimeout());
        return new com.errdeck.api.out.clickhouse.IssueStatsRollups(admin, properties.database(), properties.rollupBackfillDelay(),
                java.time.Clock.systemUTC());
    }

    /** 콘솔 조회용. api 사용자의 상한(10.5)이 걸린다. */
    @Bean
    com.errdeck.api.out.clickhouse.ClickHouseReader clickHouseReader(ClickHouseProperties properties) {
        return new com.errdeck.api.out.clickhouse.ClickHouseReader(
                new ClickHouseHttp(properties.url(), properties.apiUser(), properties.apiPassword(), properties.timeout()),
                properties.database());
    }

    /** 모니터와 웹훅 주소의 내부 주소 확인(9.4). worker 와 같은 허용 목록을 쓴다. */
    @Bean
    com.errdeck.core.net.UrlGuard urlGuard(@org.springframework.beans.factory.annotation.Value("${errdeck.uptime.allowed-hosts:}") java.util.List<String> hosts) {
        return new com.errdeck.core.net.UrlGuard(hosts.stream().filter(h -> !h.isBlank()).collect(java.util.stream.Collectors.toSet()));
    }

    @Bean
    com.errdeck.api.out.clickhouse.ClickHouseTraceStore traceStore(com.errdeck.api.out.clickhouse.ClickHouseReader reader) {
        return new com.errdeck.api.out.clickhouse.ClickHouseTraceStore(reader);
    }

    /** 감시 대상의 요청 지표(8.1). 제한 시간 2초(14.9). */
    @Bean
    com.errdeck.api.out.prometheus.PrometheusEndpointMetrics endpointMetrics(
            @org.springframework.beans.factory.annotation.Value("${errdeck.prometheus.url}") java.net.URI url) {
        return new com.errdeck.api.out.prometheus.PrometheusEndpointMetrics(url, java.time.Duration.ofSeconds(2));
    }

    @Bean
    com.errdeck.api.out.clickhouse.ClickHouseEventStats eventStats(com.errdeck.api.out.clickhouse.ClickHouseReader reader,
                                                                   com.errdeck.api.out.clickhouse.IssueStatsRollups rollups) {
        return new com.errdeck.api.out.clickhouse.ClickHouseEventStats(reader, rollups::ready);
    }

    /** PostgreSQL 은 Flyway 가, ClickHouse 는 이 실행기가 api 가 뜰 때 스키마를 맞춘다. 실패하면 api 는 뜨지 않는다. */
    @Bean
    @ConditionalOnBooleanProperty(name = "errdeck.clickhouse.migrate", matchIfMissing = true)
    ApplicationRunner clickHouseSchema(ClickHouseMigrator migrator, com.errdeck.api.out.clickhouse.IssueStatsRollups rollups) {
        return args -> {
            migrator.migrate();
            startRollupBackfill(rollups);
        };
    }

    /**
     * 굵은 집계에 지난 건수를 옮기는 일을 1분마다 확인한다. 옮기기를 끝내거나 이미 끝나 있으면 멈춘다. 옮기기는 한 번뿐이라
     * 스프링의 스케줄러를 켜지 않고 데몬 스레드 하나로 돌린다. 실패하면 다음 확인 때 남은 달부터 다시 한다.
     */
    private static void startRollupBackfill(com.errdeck.api.out.clickhouse.IssueStatsRollups rollups) {
        var scheduler = java.util.concurrent.Executors.newSingleThreadScheduledExecutor(r -> {
            Thread thread = new Thread(r, "rollup-backfill");
            thread.setDaemon(true);
            return thread;
        });
        scheduler.scheduleWithFixedDelay(() -> {
            try {
                rollups.backfillIfDue();
                if (rollups.ready()) {
                    scheduler.shutdown();
                }
            } catch (RuntimeException e) {
                org.slf4j.LoggerFactory.getLogger(ClickHouseConfig.class).warn("굵은 집계 옮기기 실패, 1분 뒤 다시: {}", e.getMessage());
            }
        }, 0, 1, java.util.concurrent.TimeUnit.MINUTES);
    }
}
