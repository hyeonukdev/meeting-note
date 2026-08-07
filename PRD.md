# PRD — 회의록 자동화 시스템 (최종)

- **버전**: v2.0 (인터뷰 확정판) · v1.0을 대체
- **작성일**: 2026-08-06
- **대상 서버**: `vuno-Deepasr132` (Ubuntu 20.04, RTX 3090 24GB, i9-11900K 8코어/16스레드, RAM 31GB, 디스크 여유 192GB)
- **설계 원칙**: 심플 · 가볍게 · 빠르게 적용. 선택 여지가 있는 기능은 구현 순서 최후로 배치해 언제든 잘라낼 수 있게 한다.

> **v1.0과의 관계**: 아키텍처·모델·라이선스의 큰 방향은 유지한다. 단 v1.0의 전제 6개가 실측에서 사실과 달랐고(2장), 인터뷰로 12개 결정이 추가·변경되었다(3장). 충돌 시 **본 문서가 우선**한다.

---

## 1. 제품 개요

주간 개발 회의를 **녹음 버튼과 종료 버튼만**으로 기록하면 이후 전 과정이 자동으로 진행되는 사내 웹 도구.

1. **녹음 시작** → 브라우저가 마이크를 녹음(로컬에 안전 적재)
2. **종료**(또는 60분 자동 종료) → 자동 업로드 → 전사 → 화자 분리 → 요약·자동 태깅 → 저장

결과물은 회의별로 **핵심 요약 / 주요 논의·과정 / 결정 사항 / 액션 아이템(담당자·기한) / 다음 안건 / 기억해둘 점 / 화자별 전사본 / 카테고리 메타데이터**를 제공한다.

---

## 2. 실측으로 정정된 v1.0 전제

구현 전 서버를 직접 조사해 확인한 사실. **v1.0의 해당 서술은 폐기한다.**

| # | v1.0 전제 | 실측 결과 | 영향 |
|---|---|---|---|
| 1 | 11.1에서 `OLLAMA_HOST` 설정 필요 | **이미 `0.0.0.0:11434`로 설정됨** (systemd 확인) | **사전 작업 삭제** |
| 2 | web이 포트 3000 사용 | `open-webui`가 `192.168.50.132:3000` 점유. 5070·5071·5072도 RAG 스택이 점유 | **포트 재배정 (5150/5151)** |
| 3 | `qwen3.6:27b-wiki`는 라이선스·출처 불명확 → 배제 | **표준 `qwen3.6:27b`와 완전히 동일한 가중치 blob**(`sha256-83c5473…`), **LICENSE = Apache 2.0**. 차이는 `num_ctx 8192`가 박힌 것뿐. 두 태그 모두 `TEMPLATE {{ .Prompt }}`(채팅 템플릿 제거) | **배제 근거 소멸 → `-wiki` 재사용으로 VRAM 추가 0** |
| 4 | 요약 LLM 호출 시 JSON 강제 | **`/api/chat`은 `format`을 무시**(코드펜스 또는 산문 반환). **`/api/generate`는 `format:"json"`과 JSON 스키마를 모두 정확히 강제** | **`/api/generate` + JSON 스키마 확정** |
| 5 | 화자분리는 HF 토큰 필수 | `pyannote/speaker-diarization-3.1`·`segmentation-3.0` = **401(게이트)**. `speechbrain/spkrec-ecapa-voxceleb`(Apache 2.0) = **200(게이트 없음)**. `Systran/faster-whisper-large-v3` = **200** | **토큰 0으로 화자분리 가능, 전사는 애초에 토큰 불필요** |
| 6 | CPU 전사 1시간 회의 = 20~40분 | 낙관적. `large-v3` int8 + 16스레드 실측 RTF 0.5~1.0, **여기에 화자분리 CPU가 추가로 붙음** | **1시간당 45~80분으로 정정** |

기타 확인: GPU 유휴(24MiB), 인터넷 접근 정상(pypi/HF/dockerhub), 80·443·5150·5151·5152·5222·8000·8100·5020 모두 비어 있음, 기존 `rag-postgres`는 `pgvector/pgvector:pg16`, 사내 RAG(`rag-api`)의 `CHAT_MODEL`은 `qwen3.6:27b-wiki`, Ollama는 `MAX_LOADED_MODELS=2` `NUM_PARALLEL=2` `KEEP_ALIVE` 미설정(기본 5분).

---

## 3. 인터뷰로 확정된 결정 (v1.0 변경분)

| # | 항목 | v1.0 | **확정** | 이유 |
|---|---|---|---|---|
| D1 | 접속 경로 | HTTP + "원격은 Phase 2" | **Caddy HTTPS 단일 진입점 + 파일 업로드 폴백 병행** | `getUserMedia`는 secure context 필수 → HTTP로는 제품이 성립하지 않음 |
| D2 | 전사 SLA | 20~40분 | **1시간 오디오당 45~80분, 상한 90분** | 실측 기반. 결과는 회의 당일 1~2시간 내 확인 |
| D3 | 요약 모델 | 표준 `qwen3.6:27b`, `num_ctx 16384` | **`qwen3.6:27b-wiki` 재사용, `num_ctx` 미지정(8192)** | RAG가 이미 띄운 러너를 공유 → **추가 VRAM 0, RAG 지연 0** |
| D4 | 요약 방식 | 단일 호출 | **refine (누적 요약 이어가기)** | 8192 컨텍스트 대응 + 회의의 시간축 연속성 보존. 워커가 `concurrency=1`이라 병렬 이득이 애초에 없음 |
| D5 | 인증 | 없음(사내망) | **Caddy HTTP Basic Auth (공유 암호 1개, bcrypt)** | "PHI 대응"과 무인증은 양립 불가. 호스트 포트 노출도 제거해 우회 차단 |
| D6 | DB | `postgres:17` 신규 pull | **`pgvector/pgvector:pg16`** (인스턴스는 RAG와 완전 분리) | 이미지 재사용 → pull 0바이트, Phase 3 pgvector 마이그레이션 0 |
| D7 | 메타데이터 | `title`/`meeting_date` 컬럼만 | **카테고리+항목 3테이블 태그 체계 + LLM 자동 태깅 + 관리 UI** | 항목을 언제든 추가·수정할 수 있는 별도 마스터 관리가 요구사항 |
| D8 | 화자분리 | pyannote(토큰 필수), 없으면 생략 | **speechbrain ECAPA + 군집화(토큰 0)**, `HF_TOKEN` 있으면 pyannote 3.1로 자동 승격 | 게이트 없는 Apache 2.0 경로로 Phase 1에 포함. 단 **화자 라벨은 전사본 표시 전용, 요약 프롬프트에 넣지 않음** |
| D9 | 오디오 보존 | 명시 없음 | **원본 7일 보관 후 자동 삭제, wav 중간파일은 즉시 삭제, 수동 삭제 버튼** | 재처리 여지 확보 + 유출 표면 축소 |
| D10 | 상태 표시 | 5단계 폴링 | **클라이언트 3단계 + 서버 7단계 + 진행률 % + ETA + 대기열 순번** | 최장 80분 처리에서 진행률이 없으면 사용자가 고장으로 오해하고 재업로드 → 큐 폐색 |
| D11 | 실패 처리 | `FAILED`만 기록 | **전사 결과 즉시 커밋 + `TRANSCRIBED` 상태 + "요약만 재시도"/"전체 재처리". 자동 재시도 없음** | 전사(45~80분)와 요약(3~5분)의 비용 차 20배 이상을 한 트랜잭션으로 묶는 것은 설계 결함 |
| D12 | 녹음 길이 | 제한 없음 | **60분 자동 종료. 55분 경고 + 연장 1회(최대 120분)** | 리소스·컨텍스트 보호. 파일은 하나로 유지되므로 부(part) 개념 불필요 |

추가로 **녹음 데이터 유실 방지**: `MediaRecorder`를 5초 타임슬라이스로 **IndexedDB에 청크 적재**. 탭 크래시·오조작·업로드 실패 후에도 복구 배너로 살려 업로드한다(90분 회의 소멸은 되돌릴 수 없는 유일한 사고 유형).

---

## 4. 비기능 요구사항

| 항목 | 요구 | 충족 방식 |
|---|---|---|
| 분석 비용 | 0원 (유료 API 금지) | 전사·화자분리·요약 전부 로컬 |
| 라이선스 | 상업적 이용 안전 | 전 구성요소 permissive (7장) |
| 데이터 | 외부 유출 금지 | 서버 내 처리, 외부 전송 0. HTTPS + Basic Auth + 호스트 포트 비노출 |
| 한국어 | 회의록 수준 품질 | Whisper `large-v3` + Qwen3.6 27B |
| 인프라 | 기존 자원 재사용 | 호스트 Ollama 러너 공유, pgvector 이미지 재사용, 신규 모델 다운로드 0(Whisper 제외) |
| GPU | 사내 RAG 침범 금지 | 전사·화자분리 CPU, 요약은 RAG와 **동일 러너** 공유 |

---

## 5. 시스템 아키텍처

```mermaid
flowchart LR
    subgraph Browser["브라우저 (사내 PC)"]
        REC[녹음/종료 · MediaRecorder<br/>IndexedDB 청크 적재]
        UPL[파일 업로드 폴백]
    end
    subgraph Docker["Docker Compose (신규)"]
        CADDY[caddy · HTTPS :5150<br/>Basic Auth · 단일 진입점]
        WEB[web · Next.js]
        API[api · FastAPI]
        WK["worker · Celery -B<br/>faster-whisper + speechbrain"]
        DB[(db · pgvector pg16)]
        Q[(valkey · 큐)]
    end
    subgraph Host["호스트 (기존, 재사용)"]
        OLLAMA["Ollama :11434<br/>qwen3.6:27b-wiki 러너<br/>(사내 RAG와 공유)"]
    end

    REC --> CADDY
    UPL --> CADDY
    CADDY -->|"/"| WEB
    CADDY -->|"/api/*"| API
    API --> Q --> WK
    API --> DB
    WK --> DB
    WK -->|요약 HTTP| OLLAMA
```

**핵심 원칙**
- **단일 진입점**: 외부에 열리는 포트는 `5150`(HTTPS) 하나. web·api·db·valkey는 compose 내부 네트워크 전용. `5151`은 CA 인증서 배포용 평문 HTTP(경로 `/ca.crt` 단 하나만 서빙).
- **동일 오리진**: `/` → web, `/api/*` → api. **CORS 설정 자체가 불필요**해진다(v1.0의 "CORS 전체 허용"은 폐기).
- **DB = 단일 진실 공급원**, valkey = 큐/폴링, 오디오 = 도커 볼륨.
- 워커는 `--concurrency=1 -B`(beat 내장) — 순차 처리 + 일일 정리 작업을 컨테이너 1개로.

---

## 6. 처리 흐름 · 상태 머신

### 6.1 클라이언트 단계
```
RECORDING (남은 시간 카운트다운) → RECORDED (IndexedDB 저장 완료) → UPLOADING (n%)
```
- 55분: 전체 화면 오버레이 + 브라우저 알림 + 탭 제목 `⏱ 5분 후 종료`. **기본 포커스를 '연장'에 두어 Enter만으로 연장**(회의 중 조작 최소화).
- 60분(연장 시 120분): 자동 종료 → 즉시 업로드. 120분 도달 시 "새 녹음을 이어서 시작할까요?" 배너 → 별개 회의로 기록.

### 6.2 서버 단계
```
QUEUED (대기 n번째)
  → NORMALIZING     ffmpeg → 16kHz mono wav
  → TRANSCRIBING n% faster-whisper large-v3 (ko)
  → DIARIZING       speechbrain ECAPA + 군집화  (실패 시 경고만 남기고 통과)
  → TRANSCRIBED     ← 전사 결과 커밋 완료 (재시도 분기점)
  → SUMMARIZING k/m refine 요약 + 자동 태깅
  → DONE
        ↘ FAILED (error 기록, 이전 단계 산출물 보존)
```

### 6.3 진행률·ETA 산출
| 단계 | 진행률 근거 |
|---|---|
| UPLOADING | XHR `progress` 이벤트 |
| TRANSCRIBING | `세그먼트 종료시각 / 총 길이`. faster-whisper가 세그먼트를 스트리밍하므로 산출 가능. **5초마다 DB 갱신** |
| DIARIZING | 산출 불가 → 예상 소요시간만 표시 |
| SUMMARIZING | `청크 k / m` |

ETA = `남은 오디오 길이 × 계수`. 계수는 초기 상수(전사 1.0, 화자분리 0.25)로 시작하고, 완료 회의의 `오디오길이 : 처리시간` 실측을 누적해 갱신한다(**실측 누적은 구현 순서 최후 — 상수만으로도 동작**).

폴링: 처리 중 상세 **2초**, 목록 **5초**. `DONE`/`FAILED`면 폴링 중단.

### 6.4 큐 안정성
Celery `task_acks_late=True`, `task_reject_on_worker_lost=True`로 워커 크래시 시 작업 유실 방지. `concurrency=1`이므로 대기열 순번은 `QUEUED` 상태 레코드를 `created_at` 순으로 세어 계산.

---

## 7. 모델 확정 · 라이선스

| 단계 | 컴포넌트 | 선택 | 라이선스 | 비고 |
|---|---|---|---|---|
| 전사 | faster-whisper (CTranslate2) | `large-v3` (`Systran/faster-whisper-large-v3`) | MIT | 게이트 없음, 토큰 불필요. 유일한 신규 다운로드(~3GB) |
| 화자 분리 (기본) | speechbrain ECAPA + 병합 군집화 | `speechbrain/spkrec-ecapa-voxceleb` | **Apache 2.0, 게이트 없음** | 토큰 0. 화자 전환 경계는 Whisper 세그먼트를 사용 |
| 화자 분리 (승격) | pyannote.audio | `speaker-diarization-3.1` | 코드 MIT / 모델 HF 약관 동의 | `HF_TOKEN` 제공 시 자동 승격 |
| 요약 | Ollama + Qwen | **`qwen3.6:27b-wiki` (기존, RAG와 러너 공유)** | **Apache 2.0** (모델 LICENSE 실측 확인) | 다운로드 0, VRAM 추가 0 |
| 프레임워크 | Next.js / React / FastAPI / Celery | — | MIT / MIT / MIT / BSD-3 | |
| 저장/큐/프록시 | PostgreSQL(pgvector) / Valkey / Caddy | — | PostgreSQL License / BSD-3 / Apache 2.0 | |

**제외**: EXAONE(비상업), Redis(라이선스 변경 이력 → Valkey), MinIO(AGPL → 도커 볼륨), `pyannote 3.1` 기본 경로(게이트).
**폴백**: `-wiki` 태그가 사내에서 삭제·변경되면 표준 `qwen3.6:27b`(동일 blob)로 전환. 그 경우 러너가 분리되므로 `OLLAMA_MAX_LOADED_MODELS=1`을 함께 적용해 VRAM 초과를 막는다.

---

## 8. GPU·VRAM 전략

3090 1장을 사내 RAG와 공유한다.

- 사내 RAG는 `qwen3.6:27b-wiki` 러너(≈17GB)를 이미 사용한다.
- 본 시스템은 **같은 태그·같은 파라미터로 호출**하므로 그 러너를 그대로 재사용한다 → **추가 VRAM 0, RAG 축출 0, 모델 재로드 지연 0**.
- 요청에서 **`num_ctx`를 절대 지정하지 않는다.** 지정하면 별도 러너가 뜨고(17GB 추가) 24GB를 초과해 RAG와 충돌한다. 이것이 이 설계의 유일한 깨지기 쉬운 지점이므로 코드에 주석으로 명시한다.
- 전사·화자분리는 **CPU 고정**(`DEVICE=cpu`, `COMPUTE_TYPE=int8`, `cpu_threads=8`). 물리 8코어만 사용해 RAG 컨테이너용 여유를 남긴다. **정확도는 GPU와 동일**하며 속도에만 영향한다.
- GPU 전사 옵션은 제공하지 않는다(v1.0의 옵션 폐기) — RAG 침범 금지 원칙과 양립하지 않고, 60~120분 상한 하에서 CPU로 SLA를 충족한다.

---

## 9. 요약 파이프라인 (refine)

### 9.1 청킹
- 컨텍스트 8192 = 입력 + 출력. 예산: 출력 1,200토큰 + 지침 400토큰 + 누적요약 1,000토큰 → **청크 입력 ≈ 5,500토큰**.
- **청크 목표 4,000자, 오버랩 300자, 경계는 화자 턴(없으면 문장) 경계에서 자른다.** 글자 수로 문장 중간을 절단하는 것이 요약 품질을 가장 크게 망친다.
- 한국어 발화 분당 300~350자 기준 → 60분 = 4~5청크, 120분 = 9~10청크.
- **안전장치**: 청크 20개(≈5시간) 초과 시 `FAILED` 처리(무한 루프 방지).

### 9.2 refine 루프
```
누적요약 = ""
for k, 청크 in enumerate(청크들):
    응답 = ollama_generate(누적요약, 청크, k, len(청크들))   # JSON 스키마 강제
    누적요약 = 응답.rolling_summary        # 1,500자 상한 (초과 시 모델에 압축 지시)
    수집(응답.decisions, 응답.action_items, 응답.tags_*)
최종 = 마지막 응답 + 수집물 정규화·중복 제거
```
중복 제거는 코드로 처리한다(결정·액션 아이템의 문자열 정규화 후 비교). LLM에게 맡기지 않는다.

### 9.3 Ollama 호출 규약 (실측 확정)
```
POST {OLLAMA_URL}/api/generate
{
  "model": "qwen3.6:27b-wiki",
  "prompt": "<지침 + 참석자·태그 목록 + 누적요약 + 청크>",
  "stream": false,
  "think": false,                  ← 필수. 모델에 thinking 기능이 있어 미지정 시 8192 예산을 잠식
  "format": { …JSON 스키마… },      ← /api/generate에서만 강제됨 (2장 #4)
  "options": { "temperature": 0.2, "top_p": 0.9, "presence_penalty": 0 }
                                   ← num_ctx 없음(러너 공유). 샘플링 파라미터는 러너를 분기시키지 않음
}
```
- `/api/chat`은 사용 금지(이 서버 구성에서 `format`이 무시된다).
- 모델의 기본 `presence_penalty 1.5`는 구조화 추출에 불리하므로 요청 단위로 0으로 덮는다.

### 9.4 출력 JSON 스키마
```jsonc
{
  "rolling_summary": "string",              // 다음 청크로 넘길 누적 요약 (≤1500자)
  "summary_md":      "string",              // 핵심 요약 (마크다운)
  "discussion":      [{ "topic": "string", "detail": "string" }],
  "decisions":       ["string"],
  "action_items":    [{ "content": "string",
                        "owner":   { "enum": ["<참석자 목록>", ""] },   // ← 동적 enum
                        "due_date":"string" }],
  "next_agenda":     ["string"],
  "project_notes":   ["string"],
  "tags_existing":   [{ "category": "string", "value": { "enum": ["<해당 카테고리 기존 항목>"] } }],
  "tags_new":        [{ "category": "string", "value": "string" }]
}
```
**핵심 장치 — 동적 enum**: `owner`와 `tags_existing.value`의 `enum`을 요청 시점의 마스터 데이터로 채운다. `/api/generate`가 스키마를 실제로 강제하므로 **존재하지 않는 담당자·태그를 모델이 만들어낼 수 없다**(환각의 구조적 차단). 새 이름·제품명은 `tags_new`로만 나오고 `suggested` 상태로 저장된다.

### 9.5 전사 품질 장치
- `transcribe(language="ko", vad_filter=True, beam_size=5, initial_prompt=…)`
- **`initial_prompt`을 태그 마스터에서 동적 생성**한다(제품·프로젝트 항목명 나열). 사내 고유명사 인식률을 올리는 가장 저렴한 장치.
- 모델은 워커 프로세스당 1회 로드하여 warm 유지.
- 속도가 문제가 되면 `BEAM_SIZE=1`(환경변수)로 약 2배 단축 가능 — 기본값은 정확도 우선 5.

---

## 10. 메타데이터(태그) 체계

### 10.1 시드 카테고리
| 카테고리 | 유형 | 초기 항목 |
|---|---|---|
| 참석자 | 다중 | (비움 — 첫 사용 시 등록) |
| 제품 | 다중 | (비움) |
| 회의 유형 | 단일 | 주간 정례, 스프린트 계획, 회고, 디자인 리뷰, 이슈 대응, 킥오프 |
| 프로젝트/에픽 | 다중 | (비움) |
| 릴리스/스프린트 | 단일 | (비움) |

자유 태그 카테고리는 만들지 않는다(체계가 빠르게 무너진다). 카테고리 추가·삭제는 **데이터 입력이며 스키마 변경이 아니다**.

### 10.2 자동 태깅 정책
- 마스터에 **이미 있는 항목** → LLM 선택 시, **녹취록에 근거가 있으면** `confirmed`로 **자동 확정**. 근거가 없으면 `suggested`로 **강등**한다(참석자 카테고리만 예외로 폐기).
  - *(5단계 G3 비준, 2026-08-07)* 동적 enum은 "없는 값 지어내기"는 막지만 "있는 값을 근거 없이 고르기"는 막지 못한다. 5단계 심사에서 `제품:워드`가 전사본의 `"워드프레서스"`(ASR 오류) 부분문자열만으로 확정된 사례가 나왔다. 강등으로 바꾸면 오답은 확정에서 빠지고, ASR이 깨뜨린 정답(`한글과컴퓨터`)은 제안으로 살아남는다.
- 마스터에 **없는 신규 값** → `suggested`로 저장, UI에서 점선 테두리 + 승인/거절 버튼. 승인 시 `tag_options`에 등록.
- **`source=human` 우선 규칙**: 사람이 손댄 태그는 재처리 시 LLM이 덮어쓰지 못한다. 이 규칙이 없으면 재처리 한 번에 수정이 전부 사라진다.
- 관리 화면 `/settings/tags` 한 페이지에서 카테고리·항목 CRUD.

### 10.3 입력 시점
- **녹음 전/녹음 중** 자유롭게 편집 가능. 녹음 중 입력값은 **클라이언트 draft로 보관**하다가 업로드 multipart에 함께 전송한다(고아 레코드를 만들지 않는 가장 단순한 방식).
- **분석 후** 상세 화면에서 언제든 수정.
- 제목은 `2026-08-06 주간 정례`처럼 날짜+회의유형으로 자동 생성하고 수정 가능.

---

## 11. 데이터 모델 (PostgreSQL / pgvector pg16)

```sql
meetings(
  id BIGSERIAL PK, title TEXT, meeting_date DATE,
  audio_key TEXT, audio_bytes BIGINT, audio_deleted_at TIMESTAMPTZ,
  audio_expires_at TIMESTAMPTZ,            -- 업로드 + 7일
  language TEXT DEFAULT 'ko', duration_sec INT,
  status TEXT DEFAULT 'QUEUED',            -- QUEUED|NORMALIZING|TRANSCRIBING|DIARIZING
                                           -- |TRANSCRIBED|SUMMARIZING|DONE|FAILED
  progress_pct SMALLINT DEFAULT 0, eta_sec INT,
  chunk_done SMALLINT, chunk_total SMALLINT,
  reviewed BOOL DEFAULT FALSE,
  task_id TEXT, stt_model TEXT, llm_model TEXT,
  proc_sec INT,                            -- ETA 계수 학습용 실측 처리시간
  diarization_backend TEXT,                -- 설정: speechbrain|pyannote|none / 결과 전용: failed (8단계)
  error TEXT, created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ
)

transcripts(id PK, meeting_id FK UNIQUE, full_text TEXT, segments JSONB, created_at)
  -- segments: [{start, end, text, speaker}]  speaker는 없을 수 있음

summaries(id PK, meeting_id FK UNIQUE, summary_md TEXT,
          discussion JSONB, decisions JSONB, next_agenda JSONB, project_notes JSONB,
          edited BOOL DEFAULT FALSE, created_at, updated_at)

action_items(id PK, meeting_id FK, content TEXT, owner TEXT, due_date TEXT,
             done BOOL DEFAULT FALSE, source TEXT DEFAULT 'llm', created_at)

tag_categories(id PK, name TEXT UNIQUE, kind TEXT,   -- 'single' | 'multi'
               sort SMALLINT, active BOOL DEFAULT TRUE, created_at)

tag_options(id PK, category_id FK, value TEXT, aliases TEXT[],
            active BOOL DEFAULT TRUE, created_at,
            UNIQUE(category_id, value))

meeting_tags(meeting_id FK, option_id FK,
             source TEXT,    -- 'llm' | 'human'
             status TEXT,    -- 'confirmed' | 'suggested'
             created_at, PRIMARY KEY(meeting_id, option_id))
```

MVP는 앱 기동 시 `create_all` + 시드 삽입(idempotent)으로 생성한다. Alembic은 Phase 2.

---

## 12. API 명세 (FastAPI, 전부 `/api/*`)

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/meetings` | multipart(오디오 + 태그 draft + 제목) → 생성·큐잉 → `202 {meeting_id, task_id}` |
| GET | `/api/meetings?limit&cursor` | 목록 (keyset 페이지네이션, 상태·진행률·태그 포함) |
| GET | `/api/meetings/{id}` | 상세 (요약 + 전사 + 액션아이템 + 태그) |
| GET | `/api/meetings/{id}/status` | 경량 폴링 (status, progress_pct, eta_sec, chunk k/m, queue_pos) |
| PATCH | `/api/meetings/{id}` | 제목·요약·액션아이템 수정 (`edited=true`) |
| POST | `/api/meetings/{id}/resummarize` | **요약만 재시도** (전사 재사용) |
| POST | `/api/meetings/{id}/reprocess` | 전체 재처리 (오디오 존재 시에만) |
| POST | `/api/meetings/{id}/review` | 확인 완료 토글 |
| GET | `/api/meetings/{id}/audio` | **원본 오디오 스트리밍** (상세 화면 재생용). **HTTP Range 요청 지원** — 120분 파일을 처음부터 받지 않고 탐색할 수 있어야 한다. `audio_deleted_at`이 설정되었거나 파일이 없으면 **404** |
| DELETE | `/api/meetings/{id}/audio` | 오디오만 즉시 삭제 |
| DELETE | `/api/meetings/{id}` | 회의 전체 삭제 |
| GET/POST/PATCH/DELETE | `/api/tag-categories`, `/api/tag-options` | 태그 마스터 CRUD |
| PUT | `/api/meetings/{id}/tags` | 태그 지정·승인·거절 (`source=human`으로 기록) |

- 인증은 Caddy Basic Auth가 전담(API에 인증 코드 없음 — 심플 유지). 동일 오리진이므로 **CORS 불필요**.
- 요약 LLM 호출은 **워커만** 수행한다.
- 업로드 상한 300MB(Caddy `request_body`도 함께 상향). 오디오 길이 125분 초과는 거부.

---

## 13. Docker 구성

### 13.1 사전 작업
**없다.** 호스트 Ollama는 이미 `OLLAMA_HOST=0.0.0.0:11434`로 떠 있다(2장 #1). 확인만 한다:
```bash
curl -s http://localhost:11434/api/version   # {"version":"0.20.7"}
```
Basic Auth 해시 생성(1회):
```bash
docker run --rm caddy:2-alpine caddy hash-password --plaintext '원하는암호'
# 출력 $2a$14$... 를 .env 의 BASIC_AUTH_HASH 에 넣는다 (평문 저장 금지)
```

### 13.2 `docker-compose.yml`
```yaml
services:
  caddy:
    image: caddy:2-alpine
    ports:
      - "5150:5150"        # HTTPS 단일 진입점
      - "5151:5151"        # CA 인증서 배포(/ca.crt)만
    volumes:
      - ./caddy/Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy-data:/data
      - caddy-config:/config
    environment:
      BASIC_AUTH_USER: ${BASIC_AUTH_USER:-team}
      BASIC_AUTH_HASH: ${BASIC_AUTH_HASH}
    depends_on: [web, api]

  db:
    image: pgvector/pgvector:pg16          # 기존 이미지 재사용 (pull 0), Phase 3 대비
    environment:
      POSTGRES_USER: ${POSTGRES_USER:-app}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-app}
      POSTGRES_DB: ${POSTGRES_DB:-notes}
    volumes: [pg-data:/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ${POSTGRES_USER:-app}"]
      interval: 5s
      timeout: 5s
      retries: 10

  valkey:
    image: valkey/valkey:8
    volumes: [valkey-data:/data]

  api:
    build: { context: ./api, dockerfile: Dockerfile }
    environment:
      DATABASE_URL: postgresql+psycopg://${POSTGRES_USER:-app}:${POSTGRES_PASSWORD:-app}@db:5432/${POSTGRES_DB:-notes}
      REDIS_URL: redis://valkey:6379/0
      AUDIO_DIR: /data/audio
      AUDIO_RETENTION_DAYS: ${AUDIO_RETENTION_DAYS:-7}
    volumes: [audio-data:/data/audio]
    # 호스트 포트 노출 없음. 개발 중 직접 호출이 필요하면 아래를 켠다(외부 접근 불가):
    # ports: ["127.0.0.1:8100:8000"]
    depends_on:
      db: { condition: service_healthy }
      valkey: { condition: service_started }

  worker:
    build: { context: ./api, dockerfile: Dockerfile.worker }
    command: >
      celery -A worker.tasks worker -B --loglevel=info --concurrency=1
    extra_hosts:
      - "host.docker.internal:host-gateway"       # 컨테이너 → 호스트 Ollama
    environment:
      DATABASE_URL: postgresql+psycopg://${POSTGRES_USER:-app}:${POSTGRES_PASSWORD:-app}@db:5432/${POSTGRES_DB:-notes}
      REDIS_URL: redis://valkey:6379/0
      OLLAMA_URL: http://host.docker.internal:11434
      AUDIO_DIR: /data/audio
      WHISPER_MODEL: ${WHISPER_MODEL:-large-v3}
      LLM_MODEL: ${LLM_MODEL:-qwen3.6:27b-wiki}   # RAG와 러너 공유 (num_ctx 지정 금지)
      DEVICE: cpu
      COMPUTE_TYPE: int8
      CPU_THREADS: ${CPU_THREADS:-8}
      BEAM_SIZE: ${BEAM_SIZE:-5}
      DIARIZATION: ${DIARIZATION:-speechbrain}    # speechbrain | pyannote | none
      HF_TOKEN: ${HF_TOKEN:-}                     # 있으면 pyannote 3.1로 승격
      AUDIO_RETENTION_DAYS: ${AUDIO_RETENTION_DAYS:-7}
    volumes:
      - audio-data:/data/audio
      - hf-cache:/root/.cache/huggingface
      - model-cache:/root/.cache/torch
    depends_on:
      db: { condition: service_healthy }
      valkey: { condition: service_started }

  web:
    build: { context: ./web, dockerfile: Dockerfile }
    environment:
      NEXT_PUBLIC_API_BASE: /api                  # 동일 오리진 → CORS 불필요
    # 호스트 포트 노출 없음 (Caddy 뒤에만 존재)
    depends_on: [api]

volumes:
  pg-data: {}
  valkey-data: {}
  audio-data: {}
  hf-cache: {}
  model-cache: {}
  caddy-data: {}
  caddy-config: {}
```

> `ollama` 서비스와 `ollama-data` 볼륨은 **의도적으로 없다**. 호스트 인스턴스의 러너를 공유한다.

### 13.3 `caddy/Caddyfile`
```
{
    auto_https disable_redirects
}

# 앱 — HTTPS 단일 진입점 (마이크 권한을 위한 secure context)
https://192.168.50.132:5150 {
    tls internal                      # Caddy 내부 CA가 IP SAN 인증서 발급
    basic_auth {
        {$BASIC_AUTH_USER} {$BASIC_AUTH_HASH}
    }
    request_body { max_size 300MB }

    handle /api/* {
        reverse_proxy api:8000
    }
    handle {
        reverse_proxy web:3000
    }
}

# CA 인증서 배포 전용 (평문 HTTP — 신뢰 설치 전에는 HTTPS로 받을 수 없으므로)
http://192.168.50.132:5151 {
    handle /ca.crt {
        root * /data/caddy/pki/authorities/local
        rewrite * /root.crt
        file_server
    }
    handle { respond "meeting-notes CA: GET /ca.crt" 200 }
}
```
사내 PC 최초 설정: `http://192.168.50.132:5151/ca.crt` 다운로드 → OS/브라우저 신뢰 저장소에 설치(1인 1회) → `https://192.168.50.132:5150` 접속.

### 13.4 `.env.example`
```env
POSTGRES_USER=app
POSTGRES_PASSWORD=change-me
POSTGRES_DB=notes

BASIC_AUTH_USER=team
BASIC_AUTH_HASH=          # docker run --rm caddy:2-alpine caddy hash-password --plaintext '암호'

WHISPER_MODEL=large-v3
LLM_MODEL=qwen3.6:27b-wiki   # 기존 모델 재사용. num_ctx 는 코드에서 절대 지정하지 않는다
BEAM_SIZE=5                  # 1 로 낮추면 전사 약 2배 빠름 (정확도 소폭 하락)
CPU_THREADS=8                # 물리 코어 수. RAG 컨테이너용 여유 확보

DIARIZATION=speechbrain      # speechbrain(토큰 불필요) | pyannote | none
HF_TOKEN=                    # 선택. 넣으면 pyannote 3.1 로 자동 승격
                             #   https://huggingface.co/pyannote/speaker-diarization-3.1
                             #   https://huggingface.co/pyannote/segmentation-3.0  (둘 다 약관 동의 필요)

AUDIO_RETENTION_DAYS=7
MAX_RECORD_MINUTES=60        # 자동 종료
MAX_EXTENSIONS=1             # 연장 횟수 (최대 120분)
WARN_BEFORE_MINUTES=5        # 55분에 경고
```

### 13.5 `api/Dockerfile` (경량 API)
```dockerfile
FROM python:3.11-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

### 13.6 `api/Dockerfile.worker` (CPU 전용)
```dockerfile
FROM python:3.11-slim
WORKDIR /srv
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
# CPU 전용 torch — GPU 휠(2GB+)을 받지 않는다
RUN pip install --no-cache-dir torch torchaudio --index-url https://download.pytorch.org/whl/cpu
COPY requirements-worker.txt .
RUN pip install --no-cache-dir -r requirements-worker.txt
COPY app ./app
COPY worker ./worker
```

---

## 14. 프로젝트 파일 구조

```
meetingNote/
├── docker-compose.yml
├── .env.example
├── README.md                       # 설치 4단계 + CA 설치 안내
├── PRD.md                          # 본 문서
├── caddy/
│   └── Caddyfile
├── api/
│   ├── Dockerfile
│   ├── Dockerfile.worker
│   ├── requirements.txt            # fastapi, uvicorn, sqlalchemy, psycopg[binary], celery,
│   │                               # redis, pydantic, python-multipart
│   ├── requirements-worker.txt     # sqlalchemy, psycopg[binary], celery, redis, requests,
│   │                               # faster-whisper, speechbrain, scikit-learn, soundfile
│   │                               # (+ pyannote.audio — 승격 경로용, 선택)
│   ├── app/
│   │   ├── config.py               # 환경변수 일괄 (OLLAMA_URL, 모델, 상한, 보존일수…)
│   │   ├── db.py                   # 엔진/세션/Base
│   │   ├── models.py               # Meeting/Transcript/Summary/ActionItem/Tag*
│   │   ├── schemas.py              # Pydantic 응답
│   │   ├── seed.py                 # 시드 카테고리·회의유형 (idempotent)
│   │   ├── celery_app.py           # acks_late, reject_on_worker_lost, beat 스케줄
│   │   ├── routers/
│   │   │   ├── meetings.py
│   │   │   └── tags.py
│   │   └── main.py                 # create_all + seed + 라우터 등록
│   └── worker/
│       ├── audio.py                # ffprobe 길이, ffmpeg → 16k mono wav, wav 즉시 삭제
│       ├── transcribe.py           # faster-whisper warm 로드 + 5초 주기 진행률 커밋
│       ├── diarize.py              # speechbrain ECAPA + 군집화 / pyannote 승격 / none
│       ├── summarize.py            # 청킹 + refine 루프 + /api/generate 스키마 호출
│       ├── tagging.py              # 동적 enum 스키마 생성, confirmed/suggested 반영
│       ├── cleanup.py              # beat: 7일 경과 오디오 삭제
│       └── tasks.py                # process_meeting / resummarize (상태 전이 + 커밋)
└── web/
    ├── Dockerfile                  # multi-stage, output: standalone
    ├── package.json                # next 14, react 18
    ├── next.config.js
    ├── lib/
    │   ├── api.js                  # 업로드(진행률)/목록/상세/상태/태그
    │   └── recorder.js             # MediaRecorder + IndexedDB 청크 + 60분/경고/연장/복구
    └── app/
        ├── layout.jsx
        ├── globals.css             # 다크 팔레트, 녹음 버튼 시그니처
        ├── page.jsx                # 녹음 버튼 + 파일 업로드 + 목록(진행률·ETA·D-n 배지)
        ├── meetings/[id]/page.jsx  # 요약/결정/액션/태그/전사 + 재시도·삭제
        └── settings/tags/page.jsx  # 카테고리·항목 CRUD
```

---

## 15. 구현 순서

가치를 먼저 완성하고, **선택 여지가 있는 것은 뒤로** 밀어 언제든 잘라낼 수 있게 한다.

| # | 단계 | 완료 기준 | 잘라낼 수 있나 |
|---|---|---|---|
| 1 | 스캐폴딩 + compose + db/valkey + Caddy(HTTPS·Basic Auth) | `https://…:5150`에 로그인 후 빈 화면이 뜬다 | 불가 |
| 2 | 업로드 API + **파일 업로드 UI** + 목록 + 상태 폴링 | 오디오 파일을 올리면 목록에 `QUEUED`로 뜬다 | 불가 |
| 3 | 정규화 + 전사(CPU) + 진행률 % → `TRANSCRIBED` | 전사본이 저장되고 진행률이 실시간으로 오른다 | 불가 |
| 4 | refine 요약 + JSON 스키마 + 상세 화면 → `DONE` | 한국어 요약·결정·액션아이템이 표시된다 | 불가 |
| 5 | 태그 3테이블 + 시드 + 자동 태깅(동적 enum) + 관리 UI | 카테고리·항목을 추가·수정하고 자동 태깅이 채워진다 | 불가 |
| 6 | **녹음 UI** (MediaRecorder + IndexedDB + 60분/경고/연장/복구) | 녹음→자동 종료→업로드→분석이 클릭 2번으로 끝난다 | 불가 |
| 7 | 7일 자동 삭제(beat) + 확인 토글 + 재시도 2버튼 + **오디오 재생** | `D-n` 배지, 요약만 재시도가 동작한다, **상세에서 원본을 재생할 수 있다** | 축소 가능 |
| 8 | **화자분리** (speechbrain ECAPA + 군집화) | 전사본에 `화자 1/2/…` 라벨이 붙는다 | **가능 → Phase 2** |
| 9 | ETA 실측 계수 학습 | ETA가 이 서버 실제 속도를 반영한다 | **가능 (상수로 대체)** |
| 10 | pyannote 승격 경로 | `HF_TOKEN` 투입 시 화자분리 품질 상승 | **가능 → Phase 2** |

1~6까지가 제품의 본체다. 7~10은 순서대로 붙이며, 일정이 밀리면 8·9·10을 Phase 2로 넘긴다.

---

## 16. 인수 기준 (Phase 1 완료 조건)

**기동·보안**
- [ ] `docker compose up -d --build`로 caddy/web/api/worker/db/valkey **6개 서비스**가 정상 기동한다.
- [ ] `https://192.168.50.132:5150`이 Basic Auth를 요구하고, 인증 후 접속된다.
- [ ] **web·api·db·valkey의 호스트 포트가 노출되지 않는다**(`docker ps`로 확인). 즉 인증 우회 경로가 없다.
- [ ] CA 인증서 설치 후 브라우저가 마이크 권한을 요청한다(secure context 성립).

**핵심 흐름**
- [ ] 녹음 → 종료 시 오디오가 자동 업로드되고 목록에 나타난다.
- [ ] 파일 업로드 경로로도 동일하게 분석이 진행된다.
- [ ] 상태가 `QUEUED→NORMALIZING→TRANSCRIBING→DIARIZING→TRANSCRIBED→SUMMARIZING→DONE`으로 전이되며, **전사 진행률 %와 요약 청크 k/m이 UI에 실시간 반영**된다.
- [ ] `DONE` 상세에서 한국어 요약·주요 논의·결정사항·액션아이템(담당자)·다음 안건·기억해둘 점·전사본이 표시된다.
- [ ] 55분에 경고가 뜨고 Enter로 연장되며, 미응답 시 60분에 자동 종료·업로드된다.
- [ ] 녹음 중 탭을 강제 종료한 뒤 재방문하면 복구 배너로 녹음을 살려 업로드할 수 있다.

**메타데이터**
- [ ] `/settings/tags`에서 카테고리·항목을 추가·수정·비활성화할 수 있다.
- [ ] 자동 태깅이 기존 항목은 `confirmed`, 신규 값은 `suggested`로 채운다.
- [ ] 액션아이템 `owner`에 **참석자 목록에 없는 이름이 나오지 않는다**(동적 enum 검증).
- [ ] 사람이 수정한 태그가 재처리 후에도 유지된다.

**자원·성능**
- [ ] 요약 LLM 호출이 호스트 Ollama의 **`qwen3.6:27b-wiki` 러너로 나가며**, `nvidia-smi`상 **VRAM 사용량이 RAG 단독 사용 시와 동일**하다(러너 추가 생성 없음).
- [ ] 전사·화자분리가 CPU에서 수행되어 GPU 사용량이 0이다.
- [ ] 60분 오디오의 전체 처리시간이 **90분 이내**다(D2).
- [ ] Whisper 외에 신규 모델 다운로드가 발생하지 않는다.
- [ ] 분석 과정에서 외부 네트워크 전송이 없다(모델 최초 캐시 다운로드 제외).

**수명주기**
- [ ] 업로드 7일 경과 오디오가 자동 삭제되고, 회의록 본문은 남는다.
- [ ] 목록·상세에 오디오 잔여일 배지가 표시된다.
- [ ] "요약만 재시도"가 전사를 재사용해 3~5분 내에 끝난다.
- [ ] **상세 화면에서 원본 오디오를 재생할 수 있다.** 오디오가 7일 경과·수동 삭제로 사라졌으면 플레이어 대신 안내 문구가 표시된다.
  - *(7단계 착수 시 사용자 요청으로 추가, 2026-08-07)* PRD 초안에 없던 항목이다. 오디오 수명주기(`audio_deleted_at`·`D-n` 배지)와 상태를 공유하므로 7단계에 배치했다. 부수 효과로 **녹음 UI가 이어붙인 webm이 실제로 재생 가능한지**가 처음으로 검증된다 — 6단계에서 jsdom Blob으로는 증명할 수 없던 항목이다.

---

## 17. 리스크 · 결정 로그

| 항목 | 결정 | 이유 |
|---|---|---|
| GPU 공유 | 요약은 RAG와 **동일 러너 공유**, 전사·화자분리는 CPU 고정. GPU 전사 옵션 폐기 | 추가 VRAM 0. `num_ctx` 지정이 이 설계를 깨는 유일한 지점 → 코드 주석으로 고정 |
| 요약 모델 | `qwen3.6:27b-wiki` | 표준 27b와 동일 blob·Apache 2.0(실측). 다운로드 0, 러너 공유 |
| LLM 호출 | `/api/generate` + JSON 스키마 + `think:false` | `/api/chat`은 이 서버 구성에서 `format`을 무시(실측) |
| 컨텍스트 | 8192 고정, refine | 러너 공유의 대가. 4,000자 청크 + 300자 오버랩으로 흡수 |
| 화자분리 | speechbrain ECAPA(게이트 없음) 기본, pyannote 승격 | 사용자 추가 행동 0으로 Phase 1 포함. 단 **화자 라벨을 요약 프롬프트에 넣지 않는다** — 부정확한 라벨이 만드는 "A가 결정했다"류 사실 오류가 잘못된 회의록보다 나쁘다 |
| 화자분리 품질 상한 | Whisper 세그먼트를 화자 경계로 가정 | 한 세그먼트에 두 사람이 섞이면 한 명으로 뭉개진다. 원탁 단일 마이크 4~8명에서는 pyannote도 정확도가 낮으므로 **보조 정보로만 취급** |
| 마이크 접근 | Caddy `tls internal` + IP SAN + CA 1회 설치 | secure context 없이는 제품이 성립하지 않음. 사내 DNS 협조 대기 회피 |
| 인증 | Basic Auth(공유 암호) + 호스트 포트 비노출 | 사내망 격리는 접근통제가 아니다. SSO는 Phase 2 |
| DB | 신규 인스턴스 + `pgvector:pg16` 이미지 | pull 0, Phase 3 준비 완료, RAG DB와 장애·백업 분리 |
| 오디오 | 원본 7일, wav 즉시 삭제 | wav가 용량의 2/3인데 재사용 가치가 없다. 원본은 재처리 여지 |
| 실패 | 자동 재시도 없음, 단계별 수동 재시도 | Ollama 실패는 같은 이유로 재실패하며 GPU를 무의미하게 경합한다 |
| 녹음 상한 | 60분 자동 종료 + 연장 1회(120분) | 120분이 CPU 기본 모드에서 SLA를 지킬 수 있는 최대치 |
| 부(part) 개념 | 도입하지 않음 | 연장 방식(D12)을 택해 파일이 하나로 유지됨 |
| 자유 태그 | 도입하지 않음 | 자유 태그가 있으면 카테고리 체계가 빠르게 무너진다 |
| 화자 실명 | 미구현("화자 N") | 단일 마이크 한계. Phase 2 수동 매핑 |

---

## 18. 로드맵

- **Phase 1 (본 문서)**: 녹음/업로드 → 전사 → 화자분리 → 요약·자동태깅 → 저장, 목록/상세/태그관리, 7일 수명주기.
- **Phase 2**: 사내 SSO, 액션아이템 체크, 요약 수동 편집 이력, 키워드 검색(pg_trgm/pg_bigm), **화자 실명 매핑 UI + pyannote 승격**, ETA 학습, Alembic 도입, 오디오 보존기간 회의별 설정.
- **Phase 3**: `bge-m3` 임베딩 + `pgvector`(이미 pg16 이미지로 준비됨) 의미검색 RAG. 태그 체계를 필터로 결합해 "지난달 PathQuant 결정사항" 류 질의 지원. 기존 사내 RAG 자산과 연계.
