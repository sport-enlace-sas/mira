ARG CODEX_VERSION=0.180.0

# ── Stage 1: build the React UI ───────────────────────────────────
FROM mirror.gcr.io/library/node:20-slim AS ui-builder
ARG CODEX_VERSION
ARG CLAUDE_CODE_VERSION=2.1.358
WORKDIR /ui
COPY ui/mira/package.json ui/mira/package-lock.json ./
RUN npm ci --no-audit --no-fund
RUN npm install --global --no-audit --no-fund "@openai/codex@${CODEX_VERSION}"
RUN npm install --global --no-audit --no-fund "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"
COPY ui/mira/ ./
RUN npm run build

# ── Stage 2: pinned OpenCodeReview delegation binary ───────────────
FROM mirror.gcr.io/library/golang:1.25-bookworm AS ocr-builder
ARG OPEN_CODE_REVIEW_COMMIT=7a571b78d3493b249f6ad14d835c6a79a0a67d2e
RUN git clone https://github.com/alibaba/open-code-review.git /src/ocr \
 && cd /src/ocr \
 && git checkout --detach "$OPEN_CODE_REVIEW_COMMIT" \
 && test "$(git rev-parse HEAD)" = "$OPEN_CODE_REVIEW_COMMIT" \
 && CGO_ENABLED=0 go build -trimpath -buildvcs=true -o /out/ocr ./cmd/opencodereview

# ── Stage 3: backend + bundled UI ─────────────────────────────────
FROM mirror.gcr.io/library/python:3.12-slim
ARG CODEX_VERSION
ENV MIRA_CODEX_CLI_VERSION=$CODEX_VERSION
ENV MIRA_DYNAMIC_SCALING=1
LABEL org.opencontainers.image.source="https://github.com/miracodeai/mira"
LABEL org.opencontainers.image.description="Self-hostable AI code reviewer"
LABEL org.opencontainers.image.licenses="Apache-2.0"

WORKDIR /app
COPY . /app
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates bubblewrap tini \
 && rm -rf /var/lib/apt/lists/*
# Install the same locked runtime tested in CI. Keep build tooling outside the image.
RUN pip install --no-cache-dir --target /tmp/uv uv==0.14.0 \
 && /tmp/uv/bin/uv export --locked --no-cache --no-dev --extra serve --extra bedrock \
      --no-emit-project --output-file /tmp/runtime.txt > /dev/null \
 && pip install --no-cache-dir --require-hashes -r /tmp/runtime.txt \
 && pip install --no-cache-dir --no-deps "/app[serve,bedrock]" \
 && pip check \
 && rm -rf /tmp/uv /tmp/runtime.txt

# Codex CLI is bundled for the optional codex-cli backend. Keep the version
# pinned above so image rebuilds do not silently change the review runtime.
COPY --from=ui-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=ui-builder /usr/local/lib/node_modules/@openai/codex /usr/local/lib/node_modules/@openai/codex
COPY --from=ui-builder /usr/local/lib/node_modules/@anthropic-ai/claude-code /usr/local/lib/node_modules/@anthropic-ai/claude-code
RUN ln -s /usr/local/lib/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex
RUN ln -s /usr/local/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe /usr/local/bin/claude \
 && test "$(codex --version)" = "codex-cli ${CODEX_VERSION}" \
 && claude --version

# Pull the built UI in from stage 1. webhooks.create_app() picks this up
# automatically and serves it at / with SPA fallback.
COPY --from=ui-builder /ui/dist /app/ui_dist
COPY --from=ocr-builder /out/ocr /usr/local/bin/ocr
RUN ocr --version

EXPOSE 8000
# Run an init as PID 1 to reap orphaned Git and CLI subprocesses. Keeping
# `mira serve` in ENTRYPOINT lets Docker append runtime arguments to serve.
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "mira", "serve"]
