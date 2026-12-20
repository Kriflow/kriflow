# The web skin, built and served by Caddy in the `web` service (compose.yaml), so a UI-only
# change rebuilds only that image and never restarts the api and its runs.
FROM node:22.23.4-bookworm-slim AS web-build
RUN corepack enable && corepack prepare pnpm@12.15.0 --activate
WORKDIR /src
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
# sandbox-runtime's proxy, patched until upstream flushes a tunnel before closing it
COPY patches patches/
COPY apps/web/package.json apps/web/
COPY packages/connectors/sandbox/package.json packages/connectors/sandbox/
RUN pnpm install --frozen-lockfile --filter web
COPY apps/web apps/web
RUN pnpm --filter web build

# The connector sandbox's launcher and Anthropic's sandbox-runtime it runs on (ADR 0021), alone.
FROM node:22.23.4-bookworm-slim AS sandbox-build
RUN corepack enable && corepack prepare pnpm@12.15.0 --activate
WORKDIR /src
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
# sandbox-runtime's proxy, patched until upstream flushes a tunnel before closing it
COPY patches patches/
COPY apps/web/package.json apps/web/
COPY packages/connectors/sandbox/package.json packages/connectors/sandbox/
RUN pnpm install --frozen-lockfile --prod --filter kriflow-sandbox

FROM caddy:2.10.2-alpine AS web
COPY docker/Caddyfile /etc/caddy/Caddyfile
COPY --from=web-build /src/apps/web/dist /srv

# Bun, for the packages that run with it (runtime = "bun", docs/connectors.md): mise.toml's
# version, its release zip for this platform checked against the sha256 Bun publishes for it.
FROM debian:bookworm-slim AS bun
ARG TARGETARCH
ARG BUN_VERSION=1.4.5
RUN apt-get update && apt-get install -y --no-install-recommends curl unzip ca-certificates \
  && case "$TARGETARCH" in \
       amd64) zip=bun-linux-x64 sha=94559b3b528995a49452f9f2404cec74f2efd7d06e0a000a8cd214b02c3666eb ;; \
       arm64) zip=bun-linux-aarch64 sha=18656a3bf0ea5641f5796ae4213b75255579a70a0fded2f337933785568cdf84 ;; \
       *) echo "no Bun for $TARGETARCH" && exit 1 ;; \
     esac \
  && curl -fsSL -o /tmp/bun.zip "https://github.com/oven-sh/bun/releases/download/bun-v$BUN_VERSION/$zip.zip" \
  && echo "$sha  /tmp/bun.zip" | sha256sum -c - \
  && unzip -j /tmp/bun.zip "$zip/bun" -d /usr/local/bin \
  && /usr/local/bin/bun --version | grep -qx "$BUN_VERSION"

# The api (and graph-writer): the default target, so it stays last. No web skin in it.
# uv's managed Python, not Debian's: DBOS needs SQLite 3.42 or later (`unixepoch('subsec')`) and
# bookworm ships 3.40. uv and Python are mise.toml's versions.
FROM debian:bookworm-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /usr/local/bin/
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON=3.12.15 UV_PYTHON_PREFERENCE=only-managed \
    UV_PYTHON_INSTALL_DIR=/opt/python PATH="/app/.venv/bin:$PATH"
# The shared libraries and fonts a package's headless browser needs (a package installs the
# browser itself, ADR 0026); bubblewrap, socat and ripgrep for the OS sandbox every connector
# process and a Build Session's Bash run in (ADRs 0018, 0021), which the `sandbox` service of
# compose.yaml starts; the GL loaders a browser on a GPU finds the driver through (docs/deployment.md,
# GPU renders); libsm6 (and libice6), the only libraries Blender's linux build needs that the rest
# do not bring (issue 401); git, to clone a package installed from a git URL (issue 225); the font
# cache made now, which a sandboxed browser cannot write; zstd, which tools/backup_data.py
# compresses on every core with; libatomic1, which the node Playwright's Python driver ships
# needs before it can install or drive a browser (Seat on Mars, 2026-11-27); ffmpeg (and
# ffprobe), which a Build Session's Bash cuts, mixes and measures video with: a pinned Skill
# Pack's scripts have no install step to bring one, and it is a tool of the shell, as ripgrep is
RUN apt-get update && apt-get install -y --no-install-recommends \
    libnss3 libdbus-1-3 libatk1.0-0 libgbm-dev libasound2 libxrandr2 libxkbcommon-dev \
    libxfixes3 libxcomposite1 libxdamage1 libatk-bridge2.0-0 libpango-1.0-0 libcairo2 libcups2 \
    fonts-noto-core fonts-noto-color-emoji fontconfig \
    libegl1 libgles2 libgl1 \
    libsm6 \
    libatomic1 \
    bubblewrap socat ripgrep \
    zstd \
    ffmpeg \
    git ca-certificates \
  && rm -rf /var/lib/apt/lists/* \
  && fc-cache -f \
  && ldconfig -p | grep -q libSM.so.6 && ldconfig -p | grep -q libICE.so.6 \
  && ffmpeg -hide_banner -encoders | grep -q libx264 && ffprobe -version > /dev/null
# Node and npm, for the packages that install with them (ADR 0026)
COPY --from=node:22.23.4-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22.23.4-bookworm-slim /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
  && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
  && npm install -g --no-fund --no-audit pnpm@12.15.0 \
  && mkdir -m 700 /tmp/pnpm-store-operation-locks-0 \
  && node --version && npm --version && pnpm --version
# Bun and bunx, for the packages that run with it, and a Build Session's shell
COPY --from=bun /usr/local/bin/bun /usr/local/bin/bun
RUN ln -s bun /usr/local/bin/bunx && bun --version
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages packages
COPY apps/api apps/api
# The core's own default package, installed from here into /data/packages on startup (ADR 0023);
# the other defaults come from Kriflow/packages at the tags of the Default List (issue 585)
COPY connectors/python_script connectors/python_script
COPY --from=sandbox-build /src/node_modules node_modules
COPY --from=sandbox-build /src/packages/connectors/sandbox/node_modules packages/connectors/sandbox/node_modules
COPY docker/needs.sh docker/claude-in-runner docker/
RUN uv sync --locked --no-dev --all-packages \
  && python -c "import sqlite3; assert sqlite3.sqlite_version_info >= (3, 42), sqlite3.sqlite_version"
# The Claude Code CLI the Agent SDK bundles, on PATH for graphify's claude-cli backend
RUN ln -s "$(python -c 'import claude_agent_sdk, pathlib; print(pathlib.Path(claude_agent_sdk.__file__).parent / "_bundled/claude")')" \
    /usr/local/bin/claude \
  && claude --version
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health')"
CMD ["uvicorn", "--factory", "kriflow_api.main:create_app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "5"]
