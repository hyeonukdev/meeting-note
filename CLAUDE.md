# meetingNote

회의 녹음을 자동으로 전사·화자분리·요약하는 사내 웹 도구. 전 과정 로컬 처리(비용 0, 외부 전송 0).

## 세션을 새로 시작했다면

| 하고 싶은 것 | 입력 |
|---|---|
| **다음 단계 진행** | `/mn-next` |
| 특정 단계 진행 | `/mn-next 3` |
| 현재 상태만 확인 | `/mn-status` |

`/mn-next`는 `docs/STATUS.md`에서 다음 단계를 읽고 게이트 프로토콜(G0 preflight → G1 구현 → G2 심사 → G3 승인 요청)을 끝까지 수행한다. 매번 설명을 다시 할 필요가 없다.

슬래시 커맨드가 인식되지 않으면 이 한 줄을 붙여넣으면 동일하게 동작한다:

> `docs/STATUS.md`, `PRD.md`, `PLANNING.md`를 읽고 다음 단계를 `PLANNING.md` 4장 프로토콜대로 진행해줘.

## 문서 (읽는 순서)

| 문서 | 내용 |
|---|---|
| `PRD.md` | 확정 사양 v2.0. 모델·아키텍처·데이터모델·API·인수기준. **결정을 재검토하지 않는다** |
| `PLANNING.md` | 실행 계획. 에이전트 로스터, 승인 게이트(G0~G3), 단계별 계획, 롤백 규칙 |
| `docs/STATUS.md` | **진행 상태의 단일 기준.** 다음 단계·착수 준비·서버 기준 상태 |
| `docs/gates/stage-<n>.md` | 단계별 게이트 로그. **이 로그가 없는 단계는 완료가 아니다** |
| `docs/bench/stage-<n>.md` | 성능 실측 리포트 |

## 절대 금지 (사내 서비스 보호)

이 서버에는 사내 RAG 스택이 운영 중이며 RTX 3090 1장과 호스트 Ollama를 공유한다.

1. **요약 요청에 `num_ctx`를 넣지 않는다** — 별도 러너 17GB가 떠서 24GB VRAM을 초과하고 RAG가 축출된다
2. **`/api/chat`을 쓰지 않는다** — 이 서버 구성에서 `format`이 무시된다. `/api/generate` + JSON 스키마 + `think:false`
3. **`rag-*`, `open-webui`, `docs-admin`, `mcp-rag-bridge`, `rag-postgres`를 건드리지 않는다**
4. **Ollama systemd 설정을 변경하지 않는다** — 이미 필요한 설정이 되어 있다
5. **호스트 포트는 `5150`(HTTPS)·`5151`(CA 배포)만 쓴다** — web/api/db/valkey는 노출 금지
6. **GPU를 쓰지 않는다** — 전사·화자분리는 CPU 고정

## 프로젝트 전용 에이전트

`.claude/agents/`에 6개(프로젝트 스코프). 계약과 게이트 규칙은 `PLANNING.md` 2·7장.

| 에이전트 | 언제 |
|---|---|
| `preflight-guard` | **모든 단계 착수 전.** RAG 무손상·포트·Ollama 설정 확인 → GO/NO-GO |
| `stage-implementer` | 단계 구현. 한 번에 한 단계만, 스코프 고정 |
| `spec-reviewer` | 제출 시 필수. 인수기준 증거 대조 → APPROVE/REJECT |
| `resource-sentinel` | 제출 시 필수. 자원 불변식 6개 실측 → **FAIL이면 무조건 롤백** |
| `pipeline-benchmarker` | 3·4·7·8단계. CPU SLA(60분→90분) 실측 |
| `korean-quality-judge` | 4·5·8단계. 요약 환각·담당자 오류·누락 심사 |

게이트: `G0 preflight → G1 구현 → G2 심사(병렬) → G3 사람 승인`. **G3 승인 없이 다음 단계에 착수하지 않는다.**
검증 에이전트(`spec-reviewer`, `resource-sentinel`, `korean-quality-judge`)는 쓰기 권한이 없다 — 검증자가 스스로 고치면 통과의 의미가 사라진다.

## Claude Code 툴링 (이 프로젝트 전용)

세 가지 스킬 세트가 **프로젝트 스코프로만** 설치되어 있습니다. 다른 프로젝트에는 영향이 없습니다.

| 툴 | 설치 방식 | 위치 |
|---|---|---|
| superpowers | 마켓플레이스 플러그인 (project scope) | `.claude/settings.json` → `enabledPlugins` |
| grill-me | `mattpocock-skills` 플러그인에 포함 (project scope) | `.claude/settings.json` → `enabledPlugins` |
| gstack | git clone + `setup --local` | `.claude/gstack/` → `.claude/skills/gstack-*` 심볼릭 링크 |

### 언제 무엇을 쓰나

- **`/brainstorming`, `/writing-plans`, `/test-driven-development`, `/systematic-debugging`** (superpowers)
  — 계획 수립, TDD, 디버깅 같은 개발 방법론. 서브에이전트 기반 개발과 코드 리뷰 루프를 포함.
- **`/grill-me`** (mattpocock-skills) — 계획이나 설계를 확정하기 전에 집요하게 인터뷰받아
  구멍을 찾는 용도. 내부적으로 `/grilling`을 호출합니다.
- **`/gstack-*`** (55개) — 스프린트 파이프라인(Think → Plan → Build → Review → Test → Ship → Reflect).
  시작점: 새 아이디어면 `/gstack-office-hours` 또는 `/gstack-spec`, 기존 코드면 `/gstack-investigate`.
  기타 자주 쓰는 것: `/gstack-plan-eng-review`, `/gstack-review`, `/gstack-qa`, `/gstack-ship`, `/gstack-retro`.

gstack 스킬은 전부 `gstack-` 접두어를 붙여 링크했습니다. 접두어가 없으면 `review`, `spec`,
`learn` 등이 내장 스킬과 이름 충돌을 일으키기 때문입니다.

### 요구사항

gstack은 `bun`이 PATH에 있어야 동작합니다 (`~/.bun/bin/bun`, `~/.zshrc`에 등록됨).

### 재설치 / 업데이트

```bash
# 플러그인
claude plugin install superpowers@claude-plugins-official --scope project
claude plugin install mattpocock-skills@claude-plugins-official --scope project

# gstack
git clone --single-branch --depth 1 https://github.com/garrytan/gstack.git .claude/gstack
./.claude/gstack/setup --local --no-team --prefix
```

업데이트는 `/gstack-upgrade` 또는 위 setup 재실행. `--no-team`으로 설치했으므로 자동 업데이트
훅은 없습니다.
