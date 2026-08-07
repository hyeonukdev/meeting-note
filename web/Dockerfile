# multi-stage — next.config.js 의 output: 'standalone' 산출물만 실어 이미지를 가볍게 유지한다.
FROM node:20-alpine AS deps
WORKDIR /app
COPY package.json package-lock.json* ./
RUN npm install --omit=dev --no-audit --no-fund

FROM node:20-alpine AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .
ENV NEXT_TELEMETRY_DISABLED=1
# 녹음 상한·경고 시점 (PRD 13 — 하드코딩 금지). NEXT_PUBLIC_* 는 **빌드 시점**에
# 클라이언트 번들로 박히므로 런타임 environment 가 아니라 build arg 로 받는다.
# 기본값은 lib/recorder.js 의 기본값과 같다(60 / 1 / 5).
ARG NEXT_PUBLIC_MAX_RECORD_MINUTES=60
ARG NEXT_PUBLIC_MAX_EXTENSIONS=1
ARG NEXT_PUBLIC_WARN_BEFORE_MINUTES=5
ENV NEXT_PUBLIC_MAX_RECORD_MINUTES=$NEXT_PUBLIC_MAX_RECORD_MINUTES \
    NEXT_PUBLIC_MAX_EXTENSIONS=$NEXT_PUBLIC_MAX_EXTENSIONS \
    NEXT_PUBLIC_WARN_BEFORE_MINUTES=$NEXT_PUBLIC_WARN_BEFORE_MINUTES
RUN npm run build

FROM node:20-alpine AS runner
WORKDIR /app
ENV NODE_ENV=production
ENV NEXT_TELEMETRY_DISABLED=1
ENV PORT=3000
ENV HOSTNAME=0.0.0.0
COPY --from=builder /app/public ./public
COPY --from=builder /app/.next/standalone ./
COPY --from=builder /app/.next/static ./.next/static
EXPOSE 3000
CMD ["node", "server.js"]
