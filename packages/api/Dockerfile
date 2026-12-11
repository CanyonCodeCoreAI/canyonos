# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

FROM oven/bun:1.3.14-alpine AS deps
WORKDIR /app

COPY package.json bun.lock ./
COPY packages/api/package.json ./packages/api/package.json
COPY packages/ui/package.json ./packages/ui/package.json
COPY packages/web/package.json ./packages/web/package.json
COPY packages/cli-usage-api/package.json ./packages/cli-usage-api/package.json
COPY packages/sdk/package.json ./packages/sdk/package.json
COPY packages/tsconfig/package.json ./packages/tsconfig/package.json
# Bun omits packages/api/node_modules when it fully hoists deps to the root, which would break the
# COPY in the runner stage.
RUN --mount=type=cache,target=/root/.bun/install/cache bun install --frozen-lockfile --production --ignore-scripts --filter @canyonos/api \
    && mkdir -p packages/api/node_modules

FROM oven/bun:1.3.14-alpine AS runner
RUN apk upgrade --no-cache
WORKDIR /app
ENV NODE_ENV=production \
    HOST=0.0.0.0

COPY --from=caddy:2.11.9-alpine /usr/bin/caddy /usr/bin/caddy
COPY --from=deps /app/node_modules ./node_modules
COPY package.json bun.lock ./
COPY packages/tsconfig ./packages/tsconfig
COPY packages/api ./packages/api
COPY --from=deps /app/packages/api/node_modules ./packages/api/node_modules
# The runtime's gRPC service, read from its one copy in core.
COPY packages/core/canyonos_core/controller/proto/local_controller.proto ./packages/core/canyonos_core/controller/proto/local_controller.proto

WORKDIR /app/packages/api
EXPOSE 8080

USER bun

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --start-interval=2s --retries=3 \
    CMD bun -e "fetch('http://127.0.0.1:'+(process.env.PORT??8080)+'/v1/readyz').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"

CMD ["bun", "run", "src/server.ts"]
