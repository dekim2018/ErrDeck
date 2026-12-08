# ErrDeck

여러 서비스의 **에러, 요청 성능, 가동 상태**를 한곳에서 모아 보는 셀프 호스팅 모니터링 플랫폼입니다.
감시 대상에 SDK를 붙이면 예외와 요청 추적이 ErrDeck으로 들어오고, 같은 에러는 이슈 하나로 묶여 콘솔 화면에 보입니다. 포트폴리오 3번 프로젝트이고, 1번 [팬파라이브](https://github.com/dekim2018/FanPaLive)와 2번 [CoPage](https://github.com/dekim2018/CoPage)가 첫 고객입니다.

**[실측 결과](#실측-결과)** | **[결정 기록 (ADR 13개)](docs/adr/README.md)** | **[실험 기록](docs/EXPERIMENTS.md)** | **[전체 문서](docs/README.md)** | **[실행 방법](#실행-방법)**

<!-- 화면 캡처를 넣을 자리: 통합 화면(시스템별 상태와 요약 카드) 또는 이슈 상세 화면 (예: docs/images/errdeck-main.png) -->

## 한눈에 보기

| 항목 | 내용 |
| --- | --- |
| 서비스 | 에러 수집과 이슈 묶기, 성능 추적, 업타임 점검, 알림, 자체 SDK(Spring, Vue) |
| 풀려는 문제 | 감시 대상이 고장 나 에러가 몰리는 순간에도 ErrDeck이 쓰러지지 않는 것 |
| 백엔드 | Java 25, Spring Boot 4.1, Spring Security 7.1, JdbcClient(JPA 쓰지 않음), Flyway |
| 저장소 | PostgreSQL 17(이슈, 설정), ClickHouse(이벤트, 스팬, 집계), Redis 7(Streams 대기열) |
| 구조 | 부하 성격별 프로세스 3개(ingest, worker, api), 길이 상한 대기열로 연결 |
| 인프라 | Docker Compose, 서버 1대(4코어, 5,632MB) 메모리 예산, Prometheus, Grafana, Alertmanager |
| 검증 | 30분 지속 부하 90만 건 받음 = 저장, 장애 실험 6종 유실 0 중복 0 |

## 무엇을 풀려고 했나

모니터링 서비스는 **감시 대상이 고장 났을 때 가장 많은 요청을 받습니다.** 평소에는 조용하다가, 장애가 나는 순간 같은 에러가 초당 수천 건씩 몰려옵니다. 이때 ErrDeck이 같이 쓰러지면 정작 필요할 때 아무것도 볼 수 없습니다.

그래서 이 프로젝트의 무게 중심은 화면보다 서버와 인프라 설계에 있습니다.

- 수집, 처리, 조회를 **부하 성격별로 프로세스 3개**로 나누고, 그 사이를 **길이 상한이 있는 대기열**로 끊었습니다. 처리가 밀리면 대기열이 상한에서 멈추고 수집은 503으로 정중하게 거절합니다.
- 건수는 **전부 정확히** 세고, 원본은 **이슈당 분당 100건까지만** 저장합니다. 폭주가 와도 저장량이 터지지 않습니다.
- 모든 큐, 스레드 풀, 커넥션 풀, 외부 호출에 **상한과 제한 시간**을 둡니다. 메모리 예산은 4코어, 5,632MB 서버 1대 기준입니다.
- **ErrDeck이 멈춰도 감시 대상의 요청은 실패하지 않습니다.** SDK는 큐와 전송 스레드 하나로 묶어 보내고, 실패하면 버리고 셉니다.

## 주요 기능

- **에러 수집**: 예외와 스택트레이스, 요청 정보, 사용자, 태그, 빵부스러기(직전 동작), 릴리스와 환경
- **이슈**: 지문 규칙 9개로 같은 원인의 에러를 묶음. 상태(미해결, 해결, 무시, 재발), 담당자, 최초와 최근 발생, 영향 사용자 수
- **소스맵**: 릴리스별로 올린 소스맵으로 브라우저 에러를 원본 파일과 줄로 되돌림
- **성능 추적**: 요청 단위 트랜잭션과 스팬, 서비스 사이를 `traceparent` 로 이음. 엔드포인트별 p50, p95, p99, 느린 요청, 반복 쿼리(N+1) 표시
- **업타임**: HTTP 점검, 연속 2회로 다운과 복구 판정, 장애 기록, 가동률, 인증서 만료, 내부 주소 차단
- **알림**: 새 이슈, 재발, 빈도 초과, 다운, 인증서 만료, 자원 경보를 Slack과 Discord로. 폭주 중에도 재알림 간격에 한 건
- **통합 화면**: 시스템별 상태 신호와 프로젝트별 요약 카드(지표 6개). 상세 시계열은 Grafana 링크로
- **SDK**: Spring Boot Starter(서블릿, WebFlux)와 Vue SDK(실행 의존성 없음, gzip 5.4KB)

## 아키텍처

한 저장소의 코드를 역할이 다른 프로세스 3개(ingest, worker, api)로 띄웁니다. 셋은 서로 직접 부르지 않고 대기열과 저장소로만 이어집니다.

```mermaid
flowchart LR
    T["감시 대상<br/>Spring SDK, Vue SDK"] --> C["Caddy<br/>HTTPS, 경로별 분기"]
    U["콘솔 화면<br/>Vue 3"] --> C
    C -->|/ingest| I["ingest<br/>키 확인, 한도, 압축째 적재"]
    C -->|/api| A["api<br/>조회와 설정, 로그인"]
    I --> Q[["Redis Streams<br/>길이 상한 대기열"]]
    Q --> W["worker<br/>지문, 소스맵, 묶음 쓰기, 알림, 업타임"]
    W --> PG[("PostgreSQL<br/>이슈, 프로젝트, 설정")]
    W --> CH[("ClickHouse<br/>이벤트, 스팬, 분 단위 집계")]
    A --> PG
    A --> CH
    A -->|요약 지표| P["Prometheus"]
    G["Grafana"] --> P
    P --> AM["Alertmanager"]
```

| 프로세스 | 하는 일 | 부하 성격 | 멈추면 |
| --- | --- | --- | --- |
| ingest | DSN 키 확인, 크기와 속도 한도, 대기열 적재 | 짧은 I/O가 아주 많음. CPU는 거의 안 씀 | SDK가 버리고 셈. 감시 대상은 영향 없음 |
| worker | 압축 해제, 정규화, 소스맵 복원, 지문, 저장, 알림, 업타임 점검 | CPU를 많이 씀. 묶음 단위 | 대기열에 쌓임. 상한을 넘으면 ingest가 503 |
| api | 콘솔의 조회와 설정, 소스맵 업로드, 로그인 | 건수는 적지만 한 건이 무거운 집계 | 화면만 안 보임. 수집과 저장은 계속 |

| 저장소 | 담는 것 | 이유 |
| --- | --- | --- |
| ClickHouse | 이벤트, 스팬, 분 단위 집계 | 건수가 많고 한 번 쓰면 안 바뀌며 기간으로 집계해 읽음 |
| PostgreSQL | 이슈, 프로젝트, 사용자, 알림 규칙, 모니터 | 건수가 적고 상태가 자주 바뀌며 한 건씩 정확히 읽고 씀 |
| Redis | 대기열(Streams), 한도 버킷, 처리 표시 | 짧게 살고 빠르게 읽고 쓰는 것 |

<details>
<summary><b>이벤트 한 건이 지나는 길</b></summary>

1. SDK가 이벤트를 모아 압축해 `POST /ingest/{projectId}/envelope` 로 보냅니다.
2. ingest가 키와 한도를 확인하고, **본문을 풀지 않은 채** Lua 스크립트 하나로 한도 차감, 대기열 길이 확인, Redis Streams 적재를 합니다. 적재에 성공한 뒤에만 202를 줍니다.
3. worker가 소비 그룹으로 읽어 압축을 풀고 정규화, 소스맵 복원, 지문 계산을 합니다.
4. worker가 PostgreSQL에서 지문으로 이슈를 찾거나 만듭니다(캐시를 거쳐 묶음당 한 번).
5. worker가 ClickHouse에 건수는 전부, 원본은 상한 안에서 묶음으로 씁니다.
6. 쓰기에 성공한 뒤에만 대기열 항목을 확인 처리합니다. 중간에 죽으면 다른 worker가 이어받습니다.
7. 새 이슈, 재발, 빈도 초과면 알림을 보냅니다.

</details>

## 핵심 문제 해결

설계마다 고른 방법과 버린 방법을 함께 남겼습니다. 결정 13개는 [ADR](docs/adr/README.md), 작업 중 정한 것은 [CHOICES](docs/CHOICES.md)에 있습니다.

### 1. 프로세스를 도메인이 아니라 부하 성격으로 나누기

- **문제**: 수집(짧은 I/O가 아주 많음), 처리(CPU를 많이 씀), 조회(무거운 집계)를 한 프로세스에 두면 서로를 굶깁니다. 에러 폭주로 처리가 CPU를 다 쓰면 수집까지 응답하지 못합니다.
- **해결**: ingest, worker, api 세 프로세스로 나누고 컨테이너마다 CPU와 메모리 상한, 스레드 풀, GC를 역할에 맞게 따로 줬습니다([ADR 0001](docs/adr/0001-three-processes-by-load.md)).
- **결과**: 초당 5,000건 폭주 중에 콘솔의 30일 이슈 목록 조회를 초당 20번 섞어도 수집 응답 p99 **14.08ms**(목표 50ms). ClickHouse가 1코어 넘게 써도 수집은 ClickHouse를 거치지 않아 영향이 작았습니다.
- **버린 방법**: 프로세스 하나에 전부 넣기, 도메인별 MSA(프로젝트, 이슈, 알림 서비스)

### 2. 처리가 밀려도 수집이 쓰러지지 않게 (역압)

- **문제**: 대기열에 길이 제한이 없으면 폭주 때 메모리가 끝없이 늘다가 같이 죽습니다.
- **해결**
  - 대기열은 길이 상한이 있는 Redis Streams를 쓰고, 상한에 닿으면 ingest가 503으로 거절해 역압을 SDK까지 전합니다([ADR 0002](docs/adr/0002-bounded-redis-streams.md), [ADR 0010](docs/adr/0010-bounded-queues-backpressure.md)).
  - ingest는 본문을 해석하지 않고 Lua 스크립트 하나로 한도 차감, 길이 확인, 적재를 끝냅니다(Redis 왕복 한 번, [ADR 0003](docs/adr/0003-ingest-does-not-parse.md)).
- **결과**: 초당 5,000건 폭주 5분 동안 대기열이 상한 20,000에서 멈췄고 모든 요청에 응답했습니다. ingest CPU는 0.06코어 이하였습니다.
- **버린 방법**: Kafka, PostgreSQL 테이블을 대기열로 쓰기, ingest가 ClickHouse에 바로 쓰기, 막히면 오래된 것부터 조용히 버리기

### 3. 건수는 정확하게, 원본은 제한해서

- **문제**: 같은 에러가 초당 수천 건 오면 원본을 전부 저장할 수 없습니다. 그렇다고 초과분을 조용히 버리면 "몇 번 났는지"가 틀립니다.
- **해결**: 건수는 ClickHouse 집계 테이블에 전부 더하고, 원본은 이슈당 분당 100건까지만 저장합니다([ADR 0004](docs/adr/0004-exact-counts-bounded-samples.md)). 이벤트에는 issue_id 대신 지문을 넣어 두 저장소를 잇습니다([ADR 0006](docs/adr/0006-link-by-fingerprint-not-issue-id.md)).
- **결과**: 같은 에러 초당 5,000건을 30초 보냈을 때 집계 합계 **150,000** = 받은 수, 저장된 원본 **100건**
- **버린 방법**: 받은 원본을 전부 저장, 폭주 때 초과분을 조용히 버리기, 전부 PostgreSQL이나 전부 ClickHouse

### 4. 죽어도 잃지 않고, 두 번 세지 않기

- **문제**: worker가 처리 중에 죽거나 저장소가 멈추면 이벤트가 사라지거나 두 번 저장될 수 있습니다.
- **해결**: 저장에 성공한 뒤에만 대기열 항목을 확인 처리하고, 죽은 worker의 미확인 항목은 다른 worker가 이어받습니다. 중복은 대기열 항목 단위로 10분간 걸러 냅니다.
- **결과**: 장애 실험 6종에서 유실 0, 중복 0([docs/EXPERIMENTS.md](docs/EXPERIMENTS.md) 18.4)
- **실험으로 찾은 버그**: 처음에는 처리한 event_id마다 Redis 키를 1시간씩 남겼습니다. 초당 5,000건이면 약 6.5분 만에 Redis 데이터 상한(256MB)을 넘어 쓰기가 거절되는 것을 조회 간섭 실험에서 찾았습니다. 고치기 전에는 1시간 동안 351만 건을 처리하자 키가 약 457MB까지 쌓였습니다. 중복 확인을 대기열 항목 단위 10분으로 바꾼 뒤에는 30분 지속 부하 5분 시점에 키 15,870개, 3.4MB였습니다.

### 5. 모든 대기 공간에 상한과 제한 시간 두기

- **문제**: 가상 스레드는 기다리는 요청에 천장이 없어, 상한 없이 쓰면 힙이 넘칩니다.
- **해결**: 가상 스레드는 기다리는 일에만 쓰고 상한은 직접 만들었습니다([ADR 0009](docs/adr/0009-virtual-threads-only-for-waiting.md)). 자원 실험에서 찾은 문제를 하나씩 고쳤습니다.
  - ingest: 연결 2,000개의 톰캣 버퍼가 힙을 채워 전체 GC가 15번 났습니다. 동시 연결을 500으로 묶어 같은 부하에서 응답 p50 **1.6초 → 3.4ms**, 전체 GC 0번이 되었습니다.
  - api: 초당 300번 이슈 목록 조회에 힙 부족으로 죽었습니다. ClickHouse 조회를 동시 8개로 묶고, 자리가 없으면 0.5초 안에 503을 줍니다.
  - worker: 쓰기 큐를 봉투가 아니라 이벤트 수로 세도록 바꿔 `GC overhead limit exceeded` 를 없앴습니다.
- **버린 방법**: 모든 일을 가상 스레드로, 공용 포크조인 풀과 병렬 스트림, 큰 스레드 풀 하나를 여러 용도로 공유

### 6. ErrDeck이 멈춰도 감시 대상은 멀쩡하게

- **문제**: 모니터링 SDK가 감시 대상의 요청을 느리게 하거나, ErrDeck 장애가 감시 대상 장애로 번지면 안 됩니다.
- **해결**: SDK는 큐와 전송 스레드 하나로 묶어 보내고, 실패하면 버리고 셉니다. 성능 통계는 Prometheus 지표로, 원인 분석은 표본 추적으로 나눴습니다([ADR 0008](docs/adr/0008-metrics-for-stats-traces-for-causes.md)).
- **결과**: ErrDeck 전체(프로세스 3개와 저장소 3개)를 내려도 데모 앱 요청 9,000건이 모두 응답했고 제한 시간 초과는 0건이었습니다. 추적 표본 1.0에서 SDK를 켠 쪽과 끈 쪽의 p99 차이는 중앙값 0~0.09ms였습니다.

## 실측 결과

목표는 기획서 2.2의 값이고, 결과는 [docs/EXPERIMENTS.md](docs/EXPERIMENTS.md)에 환경과 커밋을 함께 적었습니다. 아래는 4코어 맥(도커 가상 머신 4코어, 3.9GB)에서 컨테이너 상한을 건 채로 잰 값입니다.

| 목표 | 결과 |
| --- | --- |
| 초당 500건을 30분 동안 지연 누적 없이 | **받음 900,000 = 저장 900,000.** 대기열 최대 59 봉투 |
| 수집 응답 p99 50ms 이하 | **6.65ms** |
| 수신부터 조회 가능까지 p95 5초 이하 | **1.43초** |
| 초당 5,000건 폭주에서 응답하고 건수가 정확함 | 대기열이 상한에서 멈추고 모든 요청에 응답. 30일 조회를 초당 20번 섞어도 수집 p99 **14ms** |
| 추적을 켠 SDK의 추가 지연 p99 1ms 이하 | SDK를 켠 쪽과 끈 쪽의 차이 **0~0.09ms** |
| ErrDeck이 멈춰도 감시 대상 요청이 실패하지 않음 | 전체를 내려도 데모 앱 **9,000 요청 모두 응답**, 제한 시간 0 |
| 장애 실험(worker 강제 종료, ClickHouse 정지 등 6종) | **유실 0, 중복 0** |

<details>
<summary><b>장애 실험과 자원 실험 요약</b></summary>

| 장애 실험 | 결과 |
| --- | --- |
| worker 강제 종료 | 받음 30,000, 저장 30,000. event_id 중복 0 |
| ClickHouse 2분 정지 | 받음 85,000, 저장 85,000. 정지 중 메모리가 계속 늘지 않고 재개 뒤 대기열이 비움 |
| Redis 재시작 | 잃은 것 0 |
| PostgreSQL 1분 정지 | 잃은 것 0. worker는 재개 뒤 밀린 것을 모두 처리 |
| ErrDeck 전체 정지 | 데모 앱 9,000 요청 모두 응답, p99 16.8ms |
| worker 2대 | 받음 75,000, 저장 75,000, 중복 처리 0, 중복 점검 0 |
| Redis 주소 바뀜 | 고치기 전 봉투 3,000개 중 503이 2,596개. Lettuce의 DNS 캐시가 도커 DNS TTL 600초를 따른 것이 원인. 캐시 최대 5초, 재연결 간격 최대 2초로 고친 뒤 503은 Redis가 멈춰 있던 동안의 32개뿐 |

| 자원 실험 | 결과 |
| --- | --- |
| worker GC 비교 | Parallel 14,296건/초, G1 5,436건/초, Serial 11,398건/초 → Parallel 채택 |
| ClickHouse 묶음 크기 | 500: 2,346건/초, 5,000: 12,619건/초, 50,000: 힙 초과로 멈춤 → 5,000 채택 |
| 압축 객체 헤더 | 켬 17,933건/초, 끔 14,897건/초 → 켬 |
| 서버 코어 수 | 4코어 11,366건/초, 2코어 10,836건/초. worker CPU가 병목이 아님을 확인 |
| 소스맵 해석기 | 실제 Vite 번들 소스맵 583KB를 3.05ms에 해석, 위치 하나 찾기 61ns([ADR 0007](docs/adr/0007-sourcemap-parser-in-java.md)) |

</details>

## 기술 스택

| 영역 | 기술 |
| --- | --- |
| Backend | Java 25, Spring Boot 4.1, Spring Security 7.1, JdbcClient(JPA 쓰지 않음), Flyway |
| Frontend | Vue 3, Vite, Pinia |
| Data | PostgreSQL 17, ClickHouse, Redis 7(Streams) |
| Observability | Prometheus, Grafana(대시보드 5개), Alertmanager(경보 규칙 8개) |
| Infra | Docker Compose(컨테이너마다 CPU와 메모리 상한), Caddy |
| Test | JUnit 5, Testcontainers, Vitest |

## 실행 방법

JDK 25와 Docker가 필요합니다. 도커 가상 머신에 메모리를 4GB 안팎으로 줍니다(코어 4개, 3.9GB에서 전체를 돌렸습니다). 콘솔 화면을 띄우려면 Node.js 22.12 이상([nodejs.org](https://nodejs.org)의 설치 파일)이 필요합니다.

```bash
# 1. 전체를 띄운다 (ingest, worker, api는 이미지 안에서 빌드)
./gradlew :demo-api:bootJar :loadgen:installDist
docker compose --profile core --profile obs up -d --build --wait

# 2. 데모 프로젝트를 넣고 데모 앱으로 에러를 만든다
docker compose exec -T postgres psql -U errdeck < scripts/demo/seed.sql
DEMO_ERRDECK_DSN=http://demoapikey@ingest:8080/9001 docker compose --profile demo up -d --build demo-api demo-api-downstream
curl localhost:8090/demo/handled/1

# 3. 콘솔 화면 (http://localhost:5173)
cd web && npm ci && ERRDECK_API=http://localhost:18081 npm run dev
```

<details>
<summary><b>단계별 자세한 설명</b></summary>

### 1. 전체를 띄운다

ingest, worker, api는 이미지 안에서 빌드됩니다. 데모 앱과 loadgen만 먼저 빌드해 둡니다.

```bash
./gradlew :demo-api:bootJar :loadgen:installDist
docker compose --profile core --profile obs up -d --build --wait
```

`core` 프로필은 저장소 3개와 ingest, worker, api를, `obs` 프로필은 Prometheus, Grafana, Alertmanager와 수집기를 띄웁니다. api가 뜰 때 스키마를 적용합니다.

### 2. 데모 앱으로 에러를 만든다

데모 프로젝트(ID 9001, 키 `demoapikey`)를 넣고 데모 앱 둘을 띄웁니다. 프로젝트를 먼저 넣어야 합니다. 키가 없을 때 401을 받으면 SDK가 전송을 멈춥니다.

```bash
docker compose exec -T postgres psql -U errdeck < scripts/demo/seed.sql
DEMO_ERRDECK_DSN=http://demoapikey@ingest:8080/9001 docker compose --profile demo up -d --build demo-api demo-api-downstream

curl localhost:8090/demo/handled/1     # 500 으로 끝나는 예외. 이슈가 된다
curl localhost:8090/demo/bad-request   # 400. 이슈가 되지 않는다
curl localhost:8090/demo/chain/3       # 데모 앱 둘을 지나는 요청. 추적 화면에서 한 그림으로 보인다
```

데모 앱은 뜨는 데 10초쯤 걸립니다.

### 3. 콘솔 화면을 본다

```bash
cd web
npm ci
ERRDECK_API=http://localhost:18081 npm run dev    # http://localhost:5173
```

처음 가입한 사용자가 관리자가 되어 시스템을 만들 수 있습니다. 데모 앱의 이슈를 보려면 그 사용자를 `데모 앱` 시스템의 구성원으로 넣습니다.

```bash
docker compose exec postgres psql -U errdeck -c "insert into system_members (system_id, user_id, role) select s.id, u.id, 'OWNER' from systems s, users u where s.name = '데모 앱' and u.email = '가입한 이메일'"
```

### 4. 내린다

```bash
docker compose --profile core --profile obs --profile demo stop     # 데이터는 볼륨에 남는다
docker compose --profile core --profile obs --profile demo down -v  # 데이터까지 지운다
```

</details>

<details>
<summary><b>주소와 포트</b></summary>

다른 프로젝트와 함께 띄워도 겹치지 않게 호스트 포트를 옮겨 두었습니다.

| 주소 | 내용 | 바꾸는 환경 변수 |
| --- | --- | --- |
| http://localhost:18080 | ingest | `ERRDECK_INGEST_HOST_PORT` |
| http://localhost:18081 | api | `ERRDECK_API_HOST_PORT` |
| http://localhost:5173 | 콘솔(개발 서버) | |
| http://localhost:13000 | Grafana(익명 보기, 관리자 admin / admin). 대시보드는 ErrDeck 폴더 | `ERRDECK_GRAFANA_PORT` |
| http://localhost:19090 | Prometheus | `ERRDECK_PROMETHEUS_PORT` |
| http://localhost:19093 | Alertmanager | `ERRDECK_ALERTMANAGER_PORT` |
| http://localhost:8090 | 데모 앱 | `DEMO_PORT` |
| localhost:15432, 16379, 18123 | PostgreSQL, Redis, ClickHouse(HTTP). 계정은 모두 `errdeck` / `errdeck` | |

프로세스의 지표(`/actuator/prometheus`)는 컨테이너 안의 관리 포트 8091로만 나오고 호스트에는 열지 않습니다.

</details>

<details>
<summary><b>개발할 때: 프로세스를 호스트에서 띄우기</b></summary>

저장소만 compose로 띄우고 프로세스는 Gradle로 띄울 수 있습니다. 스키마는 api가 적용하므로 api를 먼저 띄웁니다.

```bash
docker compose up -d                 # 저장소 3개만
./gradlew :api:bootRun               # 8081
./gradlew :ingest:bootRun            # 8080
./gradlew :worker:bootRun            # 8082
```

포트는 `ERRDECK_INGEST_PORT`, `ERRDECK_API_PORT`, `ERRDECK_WORKER_PORT` 로 바꿉니다.

</details>

<details>
<summary><b>테스트</b></summary>

```bash
./gradlew build                      # 자바 모듈 전체. Testcontainers 라 도커가 떠 있어야 한다
cd sdk-vue && npm ci && npm test     # Vue SDK
cd web && npm ci && npm test         # 콘솔 화면
```

</details>

<details>
<summary><b>실험 다시 돌리기</b></summary>

부하, 자원, 장애 실험은 스크립트로 다시 돌릴 수 있습니다. 실험 프로젝트를 먼저 넣습니다.

```bash
docker compose exec -T postgres psql -U errdeck < scripts/experiments/seed.sql
python3 scripts/experiments/load.py sustained          # 지속 부하. diversity, interference, sdk-overhead
python3 scripts/experiments/resources.py gc            # 자원 실험 7종. 이름은 스크립트 첫머리에
python3 scripts/chaos/chaos.py worker-kill             # 장애 실험 6종
scripts/chaos/redis-recreate.sh                        # Redis 를 새 주소로 다시 만들기
```

도커 가상 머신의 코어가 10개보다 적으면 `ERRDECK_STACK_CPUS=0-3 ERRDECK_LOADGEN_CPUS=0-3` 을 함께 줍니다. 노트북이면 `caffeinate -i` 로 잠자기를 막습니다. 잠자기에 들면 도커와 부하 도구가 함께 멈춰 결과가 무효가 됩니다.

</details>

## 감시 대상에 붙이기

스프링 서비스는 Starter SDK 의존성을 넣고 DSN 하나만 설정하면 500번대로 끝난 예외, 스케줄과 비동기 작업의 예외, `log.error` 의 예외를 잡아 보냅니다.

```yaml
errdeck:
  dsn: https://<공개 키>@<ErrDeck 주소>/<프로젝트 ID>
  environment: production
  release: ${GIT_COMMIT}
  tracing:
    sample-rate: 0.1
```

<details>
<summary><b>소스맵 업로드와 그 밖의 연동</b></summary>

Vue 화면, 지표 수집(Prometheus 에이전트), 소스맵 업로드, 민감한 값 가리기까지 포함한 방법은 [docs/INTEGRATION.md](docs/INTEGRATION.md)에 있습니다. 소스맵은 빌드 뒤에 프로젝트 토큰으로 올립니다.

```bash
ERRDECK_TOKEN=edt_... scripts/upload-sourcemaps.sh http://localhost:18081 9002 demo-web@1a2b3c4 demo-web/dist
```

</details>

## 프로젝트 구조

<details>
<summary><b>폴더 구조와 패키지 규칙 펼치기</b></summary>

```text
ErrDeck/
├── core/          도메인 모델, 지문 규칙, 소스맵 해석, 봉투 형식. 스프링 없는 순수 Java
├── ingest/        수집 프로세스(8080)
├── worker/        처리 프로세스. 웹 서버는 상태 확인과 지표에만(8082)
├── api/           조회와 설정 프로세스(8081). PostgreSQL과 ClickHouse 스키마를 적용한다
├── web/           콘솔 화면(Vue 3)
├── sdk-spring/    Spring Boot Starter SDK
├── sdk-vue/       Vue SDK
├── demo-api/      Starter SDK를 붙인 데모 앱. 예외 경로마다 엔드포인트 하나
├── demo-web/      Vue SDK를 붙인 데모 화면
├── loadgen/       부하와 폭주를 만드는 명령줄 도구
├── deploy/        Caddy, Prometheus, Grafana, Alertmanager, ClickHouse 설정
├── scripts/       초기 데이터, 실험(experiments, chaos), 소스맵 업로드, 백업
└── docs/          기획과 설계 문서, 결정 기록, 실험 결과
```

각 프로세스 안의 패키지는 `domain`, `app`(포트와 서비스), `in`(web, scheduler), `out`(persistence, redis, clickhouse), `config` 로 나눕니다. 저장소 접근은 포트 뒤에 둡니다.

</details>

## 문서

| 문서 | 내용 |
| --- | --- |
| [docs/README.md](docs/README.md) | 기획과 설계 문서 20장의 목차와 읽는 순서 |
| [docs/01-PLAN.md](docs/01-PLAN.md) | 기획서. 목표, 범위, 비기능 목표 |
| [docs/02-ARCHITECTURE.md](docs/02-ARCHITECTURE.md) | 프로세스 구성, 이벤트가 지나는 길, 버린 대안 |
| [docs/12-RESOURCES.md](docs/12-RESOURCES.md) | CPU 배분, 스레드 모델, 역압, 메모리 예산, 제한 시간 |
| [docs/adr/](docs/adr/README.md) | 결정 기록 13개 |
| [docs/EXPERIMENTS.md](docs/EXPERIMENTS.md) | 부하, 자원, 장애 실험의 실측값 |
| [docs/INTEGRATION.md](docs/INTEGRATION.md) | 감시 대상에 SDK와 지표 수집을 붙이는 방법 |
| [docs/DEPLOY-OCI.md](docs/DEPLOY-OCI.md) | 오라클 무료 서버 배포 절차 |
| [docs/CHOICES.md](docs/CHOICES.md) | 작업 중에 추천안으로 정한 것과 이유. 나중에 검토할 목록 |
| [docs/WORKFLOW.md](docs/WORKFLOW.md) | 작업 절차, 작업 목록, 진행 체크 |

## 진행 상황

작업 26개 중 24개를 마쳤습니다. 팬파라이브와 CoPage는 같은 맥에서 SDK를 붙여 에러, 추적, 요약 카드가 통합 화면에 보이는 것까지 확인했습니다. 남은 것은 오라클 서버 배포(25, 설정과 절차는 준비됨)와 2코어에서의 재측정입니다. 로컬 쿠버네티스(26)는 하지 않기로 했습니다([ADR 0013](docs/adr/0013-compose-first-kubernetes-optional.md)). 자세한 체크는 [docs/WORKFLOW.md](docs/WORKFLOW.md)의 5장에 있습니다.

## 작업 방식

- 작업 하나는 이슈 하나, 브랜치 하나, PR 하나입니다.
- 브랜치는 develop에서 `feature/NN-이름` 으로 만들고, PR은 develop으로 보내며 본문에 `Closes #이슈번호` 를 적습니다.
- develop과 main에 직접 푸시하지 않습니다.
