# meetingNote

회의 녹음을 자동으로 전사·화자분리·요약하는 사내 웹 도구. 전 과정 로컬 처리(비용 0, 외부 전송 0).

사양은 `PRD.md`, 실행 계획은 `PLANNING.md`, 진행 상태는 `docs/STATUS.md`에 있다.

---

## 설치 (4단계)

### 1. 호스트 Ollama 확인

사전 작업은 없다. 호스트 Ollama는 이미 `OLLAMA_HOST=0.0.0.0:11434`로 떠 있다. 확인만 한다.

```bash
curl -s http://localhost:11434/api/version          # {"version":"0.20.7"}
curl -s http://localhost:11434/api/tags | grep wiki # qwen3.6:27b-wiki 존재
```

> 요약은 사내 RAG가 이미 띄운 `qwen3.6:27b-wiki` 러너를 **공유**한다. 추가 VRAM 0, RAG 지연 0.
> 그래서 요약 요청에 `num_ctx`를 절대 넣지 않는다 — 넣으면 별도 러너(약 17GB)가 떠서
> 24GB VRAM을 초과하고 RAG 러너가 축출된다.

### 2. `.env` 작성

```bash
cp .env.example .env
```

Basic Auth 암호 해시를 만들어 `.env`에 넣는다(평문은 저장하지 않는다).

```bash
docker run --rm caddy:2-alpine caddy hash-password --plaintext '원하는암호'
# 출력 $2a$14$... 를 .env 의 BASIC_AUTH_HASH 에 넣는다
```

> **`$`를 `$$`로 바꿔 넣는다.** `docker compose`가 `.env` 값의 `$VAR`를 변수로 해석하므로
> 해시를 그대로 붙이면 잘려서 로그인이 되지 않는다.
> `$2a$14$abc…` → `$$2a$$14$$abc…`

`POSTGRES_PASSWORD`도 임의의 강한 값으로 바꾼다.

```bash
tr -dc 'A-Za-z0-9' </dev/urandom | head -c 32; echo
```

`.env`는 `.gitignore`에 있으므로 커밋되지 않는다.

### 3. 기동

```bash
docker compose up -d --build
docker compose ps          # caddy/db/valkey/api/worker/web 6개
```

`worker` 이미지는 CPU 전용 torch 휠 때문에 최초 빌드가 몇 분~10분 이상 걸린다.

호스트에 열리는 포트는 **`5150`(HTTPS)과 `5151`(CA 배포) 둘뿐**이다. web·api·db·valkey는
compose 내부 네트워크 전용이므로 인증 우회 경로가 없다.

### 4. CA 인증서 설치 (사내 PC 1인 1회)

브라우저 마이크 권한(`getUserMedia`)은 **secure context**에서만 허용된다. 사내 DNS 없이
IP로 HTTPS를 쓰기 위해 Caddy 내부 CA가 IP SAN 인증서를 발급하며, 그 CA를 PC에 한 번
신뢰시켜야 한다.

```bash
curl -O http://192.168.50.132:5151/ca.crt
```

- **Windows**: `ca.crt` 더블클릭 → 인증서 설치 → 로컬 컴퓨터 → **신뢰할 수 있는 루트 인증 기관**
- **macOS**: 키체인 접근 → 시스템에 끌어놓기 → 해당 인증서 → 신뢰 → **항상 신뢰**
- **Ubuntu**:
  ```bash
  sudo cp ca.crt /usr/local/share/ca-certificates/meetingnote-ca.crt
  sudo update-ca-certificates
  ```
- **Firefox**는 OS 저장소를 쓰지 않는다: 설정 → 인증서 보기 → 인증 기관 → 가져오기 →
  "웹사이트 식별" 체크

설치 후 브라우저를 재시작하고 접속한다.

```
https://192.168.50.132:5150
```

Basic Auth 로그인(`.env`의 `BASIC_AUTH_USER` / 설정한 암호) 후 화면이 뜬다.

---

## 운영

```bash
docker compose ps
docker compose logs -f worker          # 전사·요약 진행 로그
docker compose restart api web
docker compose down                    # 볼륨은 유지된다
```

### 회귀 테스트

Ollama·GPU를 쓰지 않고 순수 함수와 DB만 검증한다(테스트 DB `notes_test`는 자동 생성되며
운영 DB `notes`를 건드리지 않는다).

```bash
docker compose exec worker pip install pytest pydantic   # 최초 1회, 이미지 재빌드 없음
docker compose exec worker python -m pytest /srv/tests -q
```

자세한 사정은 `api/tests/conftest.py` 첫머리에 있다.

`app/routers/` 를 직접 부르는 테스트 1개는 fastapi 가 필요해 api 컨테이너에서 돈다
(worker 에서는 자동으로 skip 된다).

```bash
docker compose exec api pip install pytest
docker cp api/tests meetingnote-api-1:/srv/tests
docker compose exec api python -m pytest /srv/tests/test_edit_guard_restore.py -q
```

### 프런트엔드 회귀 (jsdom · 브라우저 불필요)

`web/app/*.jsx` 와 `web/lib/*.js` 를 **실물 그대로** jsdom 에 마운트해 검증한다.
playwright/chromium 은 쓰지 않는다. 마지막에 **부정 대조군**(고친 것을 되돌린 사본)을
돌려 테스트가 위양성이 아님을 매번 재확인한다.

```bash
./web/tests/run.sh            # node:20-alpine 컨테이너 — 호스트 node 가 낡아도 된다
```

`web/node_modules` 와 `web/tests/build/` 는 커밋하지 않는다(`.gitignore`).

### 화자분리 끄기

`.env` 의 `DIARIZATION=none` → `docker compose up -d worker`. 상태가 `DIARIZING` 을
지나지 않고 전사본에 화자 라벨이 붙지 않는다. 60분 회의 기준 15~21분을 아낀다.
`pyannote` 는 아직 구현되지 않았다(Phase 2) — 그 값을 넣으면 경고 후 speechbrain 으로
진행한다.

이 프로젝트의 compose 명령은 **반드시 이 디렉터리에서** 실행한다. 같은 호스트에서 사내 RAG
스택(`rag-api`, `rag-ingest`, `docs-admin`, `mcp-rag-bridge`, `open-webui`, `rag-postgres`)이
운영 중이므로 `docker system prune`·`docker volume prune` 같은 전역 정리 명령은 쓰지 않는다.

## 자원 불변식

이 서버는 RTX 3090 1장과 호스트 Ollama를 사내 RAG 스택과 공유한다.

1. 요약 요청에 **`num_ctx`를 넣지 않는다** (별도 러너 17GB → VRAM 초과 → RAG 축출)
2. **`/api/chat`을 쓰지 않는다** — 이 서버 구성에서 `format`이 무시된다. `/api/generate` +
   JSON 스키마 + `think:false`
3. 전사·화자분리는 **CPU 고정**(`DEVICE=cpu`). compose에 GPU 예약을 넣지 않는다
4. 호스트 포트는 **`5150`·`5151`만** 사용한다
5. Ollama systemd 설정을 변경하지 않는다 — 이미 필요한 설정이 되어 있다
