# PLANNING — 실행 계획 · 에이전트 · 승인 게이트

- **버전**: v1.0 (2026-08-06)
- **대상**: `PRD.md` v2.0 Phase 1
- **목적**: 누가(어떤 에이전트) 무엇을 만들고, 무엇으로 검증되고, 무엇이 통과해야 다음 단계로 넘어가는지를 한 문서에 고정한다.

> **설계 관점**: 이 프로젝트의 위험은 "코드가 틀리는 것"보다 **"사내 RAG를 망가뜨리는 것"** 과 **"느려서 아무도 안 쓰는 것"** 과 **"요약이 그럴듯하게 틀리는 것"** 에 있다. 따라서 에이전트는 일반적인 코더/리뷰어 쌍이 아니라, PRD의 고유 위험 하나씩에 대응하는 **전담 감시자** 구조로 짰다.

---

## 1. 에이전트 로스터

프로젝트 전용 에이전트 6개를 `.claude/agents/`에 정의했다(프로젝트 스코프 — 다른 프로젝트에 영향 없음).

| 에이전트 | 담당 위험 | 모델 | 권한 | 산출물 |
|---|---|---|---|---|
| `preflight-guard` | 기존 RAG 스택·포트를 건드리는 변경 | sonnet | 읽기 + Bash(조회) | `GO` / `NO-GO` 판정 + 위반 목록 |
| `stage-implementer` | 스코프 크립, 미완성 단계 | opus | 읽기·쓰기·Bash | 구현 코드 + 자체 검증 로그 |
| `spec-reviewer` | PRD 인수기준 미충족, 근거 없는 "완료" 주장 | opus | 읽기 + Bash(검증) — **쓰기 불가** | `APPROVE`/`REJECT` + 항목별 증거 |
| `resource-sentinel` | **Ollama 러너 공유 파괴 · VRAM 증가 · GPU 침범** | sonnet | 읽기 + Bash(측정) | `PASS`/`FAIL` + 실측 수치 |
| `pipeline-benchmarker` | CPU SLA(60분 → 90분 이내) 미달 | sonnet | 읽기·쓰기(리포트) + Bash | RTF 실측 + SLA 판정 |
| `korean-quality-judge` | 한국어 요약의 환각·담당자 오류·누락 | opus | 읽기 + Bash(조회) | 항목별 점수 + BLOCKER 목록 |

**설계 규칙 두 가지**
1. **검증자는 고칠 수 없다.** `spec-reviewer`·`resource-sentinel`·`korean-quality-judge`에 쓰기 권한을 주지 않는다. 검증자가 스스로 고치면 "통과"의 의미가 사라진다.
2. **구현자는 스스로 승인하지 못한다.** `stage-implementer`의 자체 검증은 게이트가 아니라 제출 자격일 뿐이다.

---

## 2. 승인 게이트 모델

각 단계(PRD 15장의 1~10)는 관문 4개를 **순서대로** 통과한다.

```
G0 착수 전         preflight-guard         → GO 아니면 착수 금지
      ↓
G1 구현            stage-implementer       → 단계 완료 기준 자체 충족 + 증거 수집
      ↓
G2 자동 심사(병렬)  spec-reviewer           → APPROVE / REJECT
                   resource-sentinel       → PASS / FAIL      (모든 단계 필수)
                   pipeline-benchmarker    → 3·4·7·8단계
                   korean-quality-judge    → 4·5·8단계
      ↓
G3 사람 승인        사용자                  → 승인 없이는 다음 단계 착수 금지
```

### 2.1 판정 규칙

| 조건 | 결과 |
|---|---|
| `resource-sentinel` = **FAIL** | **즉시 반려 + 변경 롤백.** 예외 없음 — RAG에 영향이 가는 변경은 어떤 이유로도 통과시키지 않는다 |
| `spec-reviewer`에 BLOCKER 1개 이상 | 반려. BLOCKER 목록만 고쳐 재제출 |
| `spec-reviewer` = APPROVE, 나머지 PASS | G3 사람 승인 요청 |
| `pipeline-benchmarker` SLA 미달 | 반려하지 않고 **경고 + 완화안 제시**(예: `BEAM_SIZE=1`). 성능은 설정 문제일 수 있으므로 사람이 판단 |
| `korean-quality-judge` BLOCKER | 반려. 프롬프트·스키마 수정 후 재제출 |
| 같은 단계 **3회 반려** | 자동 재작업 중단 → 사람에게 에스컬레이션. 3회 실패는 구현이 아니라 **설계나 PRD가 틀렸다는 신호** |

### 2.2 사람만 할 수 있는 검증 (G3에 반드시 포함)

에이전트가 대신할 수 없는 항목. 해당 단계에서는 **사용자 확인 없이 승인 불가**다.

| 단계 | 사람이 확인할 것 |
|---|---|
| 1 | CA 인증서 설치 후 브라우저가 실제로 신뢰하는지, Basic Auth 로그인 |
| 6 | **마이크 권한 승인 → 실제 녹음 → 55분 경고·연장 → 자동 종료** (브라우저 보안 정책상 자동화 불가) |
| 6 | 탭 강제 종료 후 복구 배너로 녹음이 살아나는지 |
| 4·5 | 실제 회의 녹음 1건의 요약을 읽고 "회의록으로 쓸 만한가" 판단 |
| 8 | 화자 라벨이 실제 발화자와 얼마나 맞는지 |

### 2.3 게이트 로그

각 단계 결과를 `docs/gates/stage-<n>.md`에 남긴다. 형식:

```markdown
# Stage <n> — <제목>
- 착수: <일시>  |  제출: <일시>  |  승인: <일시>
## G0 preflight-guard
GO | NO-GO — <위반 목록 또는 "위반 없음">
## G1 stage-implementer
변경 파일: <목록>
자체 검증: <명령 + 출력 요약>
## G2 심사
- spec-reviewer: APPROVE|REJECT — 인수기준 <n>/<m> 충족, BLOCKER: <목록>
- resource-sentinel: PASS|FAIL — VRAM <before>→<after>MiB, 러너 <n>개, GPU 프로세스 <n>개
- pipeline-benchmarker: (해당 시) RTF <x>, 60분 추정 <y>분, SLA <충족|미달>
- korean-quality-judge: (해당 시) 점수 <…>, BLOCKER: <목록>
## G3 사람 승인
승인자: <사용자>  |  확인 항목: <2.2 목록>  |  비고: <…>
```

이 로그가 없는 단계는 **완료로 취급하지 않는다.** "됐다"는 말이 아니라 로그가 근거다.

---

## 3. 단계별 실행 계획

PRD 15장의 순서를 그대로 따른다. 각 단계는 **하나의 `stage-implementer` 호출**로 처리하며, 단계를 쪼개거나 합치지 않는다(게이트 단위를 흐리지 않기 위해).

| # | 단계 | 주요 산출물 | G2 심사 구성 | G3 사람 확인 |
|---|---|---|---|---|
| 1 | 스캐폴딩 + compose + db/valkey + Caddy | `docker-compose.yml`, `caddy/Caddyfile`, `.env.example`, README 설치 절차 | spec + sentinel | ✅ CA 설치·로그인 |
| 2 | 업로드 API + 파일 업로드 UI + 목록 + 폴링 | `app/models.py`, `routers/meetings.py`, `web/app/page.jsx`, `lib/api.js` | spec + sentinel | — |
| 3 | 정규화 + 전사(CPU) + 진행률 → `TRANSCRIBED` | `worker/audio.py`, `worker/transcribe.py`, `worker/tasks.py` | spec + sentinel + **bench** | — |
| 4 | refine 요약 + JSON 스키마 + 상세 화면 → `DONE` | `worker/summarize.py`, `meetings/[id]/page.jsx` | spec + sentinel + **bench** + **judge** | ✅ 요약 읽어보기 |
| 5 | 태그 3테이블 + 시드 + 자동 태깅 + 관리 UI | `models.py`(Tag*), `seed.py`, `worker/tagging.py`, `settings/tags/page.jsx` | spec + sentinel + **judge** | ✅ 태그 품질 |
| 6 | 녹음 UI (MediaRecorder + IndexedDB + 60분/연장/복구) | `lib/recorder.js`, `page.jsx` 녹음부 | spec + sentinel | ✅ **필수** — 마이크·경고·복구 |
| 7 | 7일 자동 삭제(beat) + 확인 토글 + 재시도 2버튼 | `worker/cleanup.py`, `celery_app.py`, 상세 화면 버튼 | spec + sentinel + **bench**(재요약 3~5분) | — |
| 8 | 화자분리 (speechbrain ECAPA + 군집화) | `worker/diarize.py` | spec + sentinel + **bench** + **judge** | ✅ 라벨 정확도 |
| 9 | ETA 실측 계수 학습 | `tasks.py` proc_sec 누적, ETA 산출 | spec + sentinel | — |
| 10 | pyannote 승격 경로 | `diarize.py` 분기 | spec + sentinel | ✅ HF 토큰 투입 후 |

**8·9·10은 잘라낼 수 있는 단계다.** 7단계 승인 시점에 사용자가 "여기서 멈추고 Phase 2로" 라고 하면 그대로 종료한다. 이 판단을 위해 7단계 G3에서 **잔여 단계 진행 여부를 명시적으로 묻는다.**

---

## 4. 단계 전환 프로토콜

```
1. preflight-guard 호출 → GO 확인
2. stage-implementer 호출 (단계 번호 + PRD 해당 절 + 완료 기준 전달)
3. 제출 시 spec-reviewer / resource-sentinel (+ 해당 시 bench / judge) 를 한 번에 병렬 호출
4. 반려면 BLOCKER만 담아 stage-implementer 재호출 (최대 2회 재작업)
5. 전원 통과 → docs/gates/stage-<n>.md 작성 → 사용자에게 G3 요청
   - 2.2에 해당 단계가 있으면 확인 절차를 구체적으로 안내
6. 사용자 승인 후에만 다음 단계 1번으로
```

에이전트 호출은 **`Agent` 툴로 명시적으로만** 한다. 사용자가 진행을 지시하지 않은 상태에서 다음 단계를 선행 착수하지 않는다.

---

## 5. 롤백 규칙

| 상황 | 대응 |
|---|---|
| `resource-sentinel` FAIL | 해당 단계 변경 전부 되돌린다. RAG 컨테이너·Ollama 설정에 손을 댔다면 원상 복구를 먼저 확인한 뒤 재시작 |
| RAG 컨테이너가 재시작·중단된 흔적 | 즉시 중단하고 사용자에게 보고. 자체 복구 시도 금지(사내 서비스) |
| Ollama systemd 설정 변경 | **금지.** PRD 2장 #1대로 이미 필요한 설정이 되어 있으므로 손댈 이유가 없다 |
| 포트 충돌 | 5150·5151 외 포트를 쓰지 않는다. 필요하면 사용자에게 재배정을 요청 |
| DB 마이그레이션 실패 | `pg-data` 볼륨은 본 프로젝트 전용이므로 재생성 가능. `rag-postgres`는 절대 건드리지 않는다 |

---

## 6. 착수 전 체크리스트

```
[ ] .env 작성 (POSTGRES_PASSWORD, BASIC_AUTH_HASH)
      docker run --rm caddy:2-alpine caddy hash-password --plaintext '암호'
[ ] curl -s http://localhost:11434/api/version   → 200
[ ] curl -s http://localhost:11434/api/tags      → qwen3.6:27b-wiki 존재
[ ] docker ps                                    → rag-* 6개 정상 (기준 상태 기록)
[ ] nvidia-smi                                   → VRAM 기준값 기록 (sentinel 비교 기준)
[ ] ss -tln                                      → 5150·5151 비어 있음
[ ] docs/gates/ 디렉터리 생성
[ ] (선택) 5분 분량 한국어 회의 녹음 샘플 → tests/fixtures/sample-ko.webm
      benchmarker가 이 파일을 이어붙여 60분 부하를 만든다
```

마지막 항목만 사용자 협조가 필요하다. 샘플이 없으면 3단계 벤치마크는 짧은 오디오의 RTF로 추정하며, 추정임을 리포트에 명시한다.

---

## 7. 에이전트별 상세 계약

각 에이전트의 시스템 프롬프트는 `.claude/agents/<name>.md`에 있다. 요약 계약:

### `preflight-guard`
- **입력**: 착수할 단계 번호
- **검사**: RAG 컨테이너 6개 무손상 / 5150·5151 외 포트 미점유 / Ollama systemd 미변경 / 이전 단계 게이트 로그에 G3 승인 존재 / 작업 트리에 정체불명 변경 없음
- **출력**: `GO` 또는 `NO-GO` + 위반 항목. 애매하면 `NO-GO`

### `stage-implementer`
- **입력**: 단계 번호, PRD 해당 절, 완료 기준, (재작업 시) BLOCKER 목록
- **금지**: 해당 단계 범위 밖 파일 수정, PRD에 없는 기능 추가, `num_ctx` 전송, `/api/chat` 사용, RAG 자원 접근
- **출력**: 변경 파일 목록 + 완료 기준별 검증 명령과 출력

### `spec-reviewer`
- **입력**: 단계 번호, 변경 파일 목록
- **방식**: PRD 16장 인수기준 중 해당 항목만 대조. **각 항목에 실행 가능한 증거를 요구**하고, 증거가 없으면 "충족"이 아니라 "미검증"으로 분류한다
- **추가 검사**: 스코프 크립(PRD에 없는 기능), PRD와 코드의 불일치
- **출력**: `APPROVE`/`REJECT` + 항목표 + BLOCKER 목록

### `resource-sentinel` — 이 프로젝트의 핵심 감시자
- **불변식 6개**
  1. `curl localhost:11434/api/ps` 러너가 늘지 않았다 (요약 실행 중에도 `qwen3.6:27b-wiki` 1개)
  2. `nvidia-smi` VRAM이 기준값 대비 증가하지 않았다
  3. GPU compute 프로세스에 worker 컨테이너가 없다
  4. 코드에 `num_ctx` 전송이 없다 / `/api/chat` 호출이 없다
  5. `docker ps`의 `rag-*`·`open-webui`·`docs-admin`·`mcp-rag-bridge` 6개가 착수 전과 동일하다
  6. web·api·db·valkey에 호스트 포트 노출이 없다
- **출력**: `PASS`/`FAIL` + 각 불변식의 실측값. 하나라도 어기면 `FAIL`

### `pipeline-benchmarker`
- **방식**: 샘플 오디오를 ffmpeg로 이어붙여 목표 길이를 만들고, 실제 파이프라인에 통과시켜 단계별 소요시간과 RTF를 측정
- **판정**: 60분 오디오 환산 총 처리시간 ≤ 90분(PRD D2)
- **출력**: 단계별 시간표 + RTF + SLA 판정 + 미달 시 완화안(`BEAM_SIZE=1`, 화자분리 생략 등)

### `korean-quality-judge`
- **방식**: 전사본과 요약을 대조해 **전사에 근거가 없는 내용**을 찾는다
- **BLOCKER 조건**: 참석자 목록에 없는 담당자 / 전사에 없는 결정사항 / 화자 라벨이 요약 본문에 등장(PRD D8 위반) / 명시된 결정사항 누락
- **출력**: 항목별 점수(1~5) + BLOCKER 목록 + 프롬프트 수정 제안

---

## 8. 이 계획이 지키려는 것

| 지킬 것 | 지키는 장치 |
|---|---|
| 사내 RAG가 멈추거나 느려지지 않는다 | `resource-sentinel` FAIL = 무조건 롤백, `preflight-guard`의 컨테이너 기준 상태 비교 |
| "다 됐습니다"가 근거 없이 나오지 않는다 | `spec-reviewer`가 증거 없는 항목을 "미검증"으로 분류, 게이트 로그 의무화 |
| 요약이 그럴듯하게 틀리지 않는다 | 동적 enum(구조적 차단) + `korean-quality-judge`(사후 검증) 이중 장치 |
| 느려서 안 쓰는 도구가 되지 않는다 | `pipeline-benchmarker`가 3단계부터 실측, 90분 상한을 수치로 관리 |
| 필요 없는 것을 만들지 않는다 | `stage-implementer`의 스코프 고정 + `spec-reviewer`의 스코프 크립 검사 + 8~10단계 중단 옵션 |
