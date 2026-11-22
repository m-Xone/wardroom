# wardroom-sandbox: the default execution image for agent sandboxes and Stoa app containers.
# Always launched under gVisor (--runtime=runsc), as an unprivileged user, with all caps dropped.
FROM ubuntu:24.04

ARG AGENT_UID=1000
ARG NODE_MAJOR=24
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 LC_ALL=C.UTF-8

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl wget git openssh-client gnupg \
      build-essential pkg-config cmake make \
      python3 python3-venv python3-pip python3-dev \
      jq ripgrep fd-find tree less nano file procps iproute2 netcat-openbsd \
      unzip zip xz-utils bzip2 sqlite3 libsqlite3-dev libssl-dev libffi-dev \
    && curl -fsSL https://deb.nodesource.com/setup_${NODE_MAJOR}.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && ln -sf /usr/bin/fdfind /usr/local/bin/fd \
    && rm -rf /var/lib/apt/lists/*

# uv: fast Python package/venv manager (static binaries)
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

# Unprivileged user whose uid matches the host user that owns thread workspaces.
RUN if id ubuntu >/dev/null 2>&1; then userdel -r ubuntu 2>/dev/null || true; fi \
    && groupadd -g ${AGENT_UID} agent && useradd -m -u ${AGENT_UID} -g agent -s /bin/bash agent \
    && mkdir -p /workspace /opt/venv /opt/npm && chown -R agent:agent /workspace /opt/venv /opt/npm

USER agent
ENV HOME=/home/agent \
    VIRTUAL_ENV=/opt/venv \
    NPM_CONFIG_PREFIX=/opt/npm \
    UV_LINK_MODE=copy \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:/opt/npm/bin:/home/agent/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# A writable default Python environment (pip/uv install just work, no root needed) + a small core toolkit.
RUN python3 -m venv /opt/venv \
    && uv pip install --no-cache \
         numpy pandas matplotlib requests httpx pydantic pytest ruff ipython beautifulsoup4 lxml pyyaml \
    && npm install -g --no-fund --no-audit pnpm typescript tsx \
    && npm cache clean --force \
    && git config --global init.defaultBranch main \
    && git config --global user.name "Wardroom Agent" \
    && git config --global user.email "agent@wardroom.local" \
    && git config --global --add safe.directory '*'

WORKDIR /workspace
CMD ["sleep", "infinity"]
