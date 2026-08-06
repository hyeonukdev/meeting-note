---
description: 회의록 프로젝트의 현재 진행 상태와 서버 자원 상태를 조회한다 (읽기 전용)
allowed-tools: Read, Grep, Glob, Bash
---

회의록 자동화 프로젝트의 현재 상태를 조사해 보고한다. **아무것도 수정하지 않는다.**

## 1. 진행 상태

- `docs/STATUS.md` 읽기
- `docs/gates/` 목록과 각 로그의 G3 승인 여부
- `docs/bench/` 최신 리포트의 SLA 판정

## 2. 착수 준비 상태

```bash
test -f .env && echo ".env 있음" || echo ".env 없음"
grep -c . .env 2>/dev/null
ls tests/fixtures/*.webm tests/fixtures/*.wav 2>/dev/null || echo "벤치 샘플 없음"
```
`.env`의 `POSTGRES_PASSWORD`, `BASIC_AUTH_HASH`가 채워졌는지 확인한다. **값 자체를 출력하지 않는다** — 채워졌는지 여부만 보고한다.

## 3. 서버 자원 상태

```bash
docker ps --format '{{.Names}}\t{{.Status}}\t{{.Ports}}'
curl -s --max-time 5 http://localhost:11434/api/version
curl -s --max-time 5 http://localhost:11434/api/ps
nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader
ss -tln | awk 'NR>1{print $4}' | grep -E ':(5150|5151)$' || echo "5150·5151 비어있음"
```

사내 RAG 6개(`rag-api`, `rag-ingest`, `docs-admin`, `mcp-rag-bridge`, `open-webui`, `rag-postgres`)가 정상인지, 이 프로젝트 컨테이너가 떠 있는지 구분해 보고한다.

## 4. 실행 중인 회의 처리

이 프로젝트의 DB가 떠 있으면:
```bash
docker compose exec -T db psql -U app -d notes -c \
  "select id, title, status, progress_pct, chunk_done, chunk_total, error from meetings order by id desc limit 10;" 2>/dev/null || echo "DB 미기동"
```

## 출력 형식

```
## 진행 상태
- 완료·승인된 단계: <목록>
- 다음 단계: <n> — <제목>
- 대기 중인 것: <G3 승인 대기 | 없음>

## 착수 준비
- .env: <완비 | 미비 — 무엇이 빠졌는지>
- 벤치 샘플: <있음 | 없음>

## 서버 자원
- 사내 RAG: <6개 정상 | 이상 항목>
- Ollama: <버전>, 로드된 러너 <목록>
- VRAM: <n>/<n> MiB
- 5150·5151: <비어있음 | caddy 점유>
- 이 프로젝트 컨테이너: <목록 또는 미기동>

## 처리 중인 회의
<표 또는 "없음">

## 다음에 할 일
<한 줄. 보통 "/mn-next" 또는 준비 항목 보완>
```
