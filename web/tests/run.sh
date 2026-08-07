#!/bin/sh
# 프런트엔드 회귀 — 한 줄 실행.
#
#   ./web/tests/run.sh
#
# 호스트 node 는 v12 라 쓸 수 없고(`node:20-alpine` 컨테이너를 쓴다), playwright/
# chromium 은 금지되어 있다(2026-08-06 하드 다운 대응). 이 스크립트는 GPU 를 쓰지
# 않고, 사내 RAG 컨테이너를 건드리지 않으며, 호스트 포트를 열지 않는다.
#
# 최초 1회는 npm 레지스트리에서 jsdom·esbuild 를 받는다(web/node_modules — 커밋 금지,
# .gitignore 에 있다). 두 번째부터는 캐시로 즉시 끝난다.
set -e

REPO=$(cd "$(dirname "$0")/../.." && pwd)
IMAGE=${NODE_IMAGE:-node:20-alpine}

exec docker run --rm \
  -v "$REPO":/repo \
  -w /repo/web \
  -u "$(id -u):$(id -g)" \
  -e HOME=/tmp \
  -e npm_config_cache=/tmp/.npm \
  "$IMAGE" \
  sh -c 'npm install --no-audit --no-fund --loglevel=error && node tests/run.mjs "$@"' -- "$@"
