# syntax=docker/dockerfile:1
# The board as a rootless container: no systemd, no root. Runs the same on Docker, Podman, a VPS and Azure Container Apps.
#   docker build -t board .
#   docker run -p 7820:7820 -v board-data:/data -e BOARD_MOBILE_BEARER_TOKEN=... board

FROM python:3.12-slim AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
RUN --mount=type=secret,id=ca,target=/etc/ssl/certs/ca-certificates.crt apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install uv==0.13.9
WORKDIR /src
COPY pyproject.toml uv.lock ./
# exactly what uv.lock pins, runtime dependencies only, into a venv the final stage copies whole
RUN --mount=type=secret,id=ca,target=/etc/ssl/certs/ca-certificates.crt \
    UV_PROJECT_ENVIRONMENT=/opt/venv uv sync --system-certs --frozen --no-dev --no-install-project

FROM python:3.12-slim
# tini: PID 1 that hands SIGTERM on and reaps children (Azure Container Apps has no `init: true`); git: the board drives it
RUN apt-get update && apt-get install -y --no-install-recommends git tini ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --create-home --home-dir /home/board --shell /usr/sbin/nologin board \
    && mkdir /data && chown board:board /data
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY --chown=root:root --chmod=u=rwX,go=rX server.py board-settings.example.json authority.example.md policy.example.json ./
COPY --chown=root:root --chmod=u=rwX,go=rX board ./board
COPY --chown=root:root --chmod=u=rwX,go=rX prompts ./prompts
COPY --chown=root:root --chmod=u=rwX,go=rX static ./static
COPY --chown=root:root --chmod=u=rwX,go=rX plugins ./plugins
COPY --chown=root:root --chmod=u=rwX,go=rX patches ./patches
COPY --chown=root:root --chmod=u=rwX,go=rX deploy/vps ./deploy/vps
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/board \
    BOARD_DATA_DIR=/data \
    BOARD_BIND_HOST=0.0.0.0 \
    BOARD_PORT=7820 \
    BOARD_NO_BROWSER=1 \
    BOARD_SELF_UPDATE=0 \
    BOARD_DOTENV=0
USER board
VOLUME /data
EXPOSE 7820
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD ["python", "-I", "-c", "import os,sys,urllib.request as u; sys.exit(0 if u.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('BOARD_PORT', '7820'), timeout=4).status == 200 else 1)"]
# exec form, so SIGTERM reaches the board's handler (board/app.py), which writes the state once more before it exits
ENTRYPOINT ["tini", "--", "python", "-I", "server.py"]
