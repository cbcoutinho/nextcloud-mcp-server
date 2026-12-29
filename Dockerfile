FROM docker.io/library/python:3.14-slim-trixie@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0

COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /uvx /bin/

# Install dependencies
# 1. curl (required for container healthcheck probes)
# 2. git (required for caldav dependency from git)
# 3. sqlite for development with token db
#
# `apt-get upgrade` picks up Debian security fixes published after the pinned
# base digest was built; the image scan (.github/workflows/image-scan.yml)
# fails on any fixable High/Critical, and those land well before a new digest.
#
# The base image's pip is removed: nothing runs it (the app lives in
# /opt/venv, managed by uv), and its vendored urllib3/msgpack/setuptools copies
# lag upstream and show up as High CVEs in the scan.
#
# The base image ships its standard library uncompiled, so compile it here; see
# UV_COMPILE_BYTECODE below for why.
RUN apt-get update && apt-get upgrade -y \
 && apt-get install --no-install-recommends --no-install-suggests -y \
    curl \
    git \
    sqlite3 \
    tesseract-ocr \
 && apt-get clean && rm -rf /var/lib/apt/lists/* \
 && rm -rf /usr/local/bin/pip* /usr/local/lib/python3.*/site-packages/pip \
    /usr/local/lib/python3.*/site-packages/pip-*.dist-info \
    /usr/local/lib/python3.*/ensurepip/_bundled \
 && python -m compileall -q /usr/local/lib/python3.*

# Build in /src, run in /app, keep the venv in /opt/venv. The three have
# different lifetimes: /opt/venv is immutable code, /app is mutable runtime
# state (settings.toml, data/), /src is build-only. UV_PROJECT_ENVIRONMENT is
# what stops uv defaulting the environment to <project>/.venv.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
# The runtime user cannot write bytecode caches into these root-owned paths, so
# without this every new process, each PDF worker included, recompiles all it
# imports.
ENV UV_COMPILE_BYTECODE=1
WORKDIR /src

COPY pyproject.toml uv.lock README.md .
# uv resolves the workspace from every member's pyproject.toml, so each
# member's metadata is needed before the dependency layer.
COPY packages/nextcloud-client/pyproject.toml packages/nextcloud-client/
# One line per plugins/<name>: a member missing here fails `uv sync --locked`.
COPY plugins/example/pyproject.toml plugins/example/
COPY plugins/sar/pyproject.toml plugins/sar/

# In-repo plugins to install (ADR-044 §6), space-separated names of
# plugins/<name>, each its `plugin-<name>` dependency group: e.g.
# --build-arg PLUGINS="example". Empty, the default, is core only. An unknown
# name fails the build (uv: group not found). Plugins from other repositories
# build FROM this image instead (docs/installation.md).
ARG PLUGINS=""

# --no-build: every third-party dependency must arrive as a wheel, so no
# dependency's setup.py executes at image-build time (docker:S8541). The
# workspace's own packages are still built by the second sync: their backend
# is uv_build, which runs inside uv, and --no-build only forbids *editable*
# installs of them, so --no-editable keeps both syncs under the flag.
#
# TEMPORARY (Deck card #1488): mcp comes from a git branch and has no wheel, so
# the first sync skips it and the second one builds it, without --no-build.
RUN uv sync --locked --no-dev --no-install-workspace --no-build --no-cache \
    --no-install-package mcp --no-install-package mcp-types \
    --extra semantic --extra postgres --extra observability \
    $(for p in $PLUGINS; do printf -- '--group plugin-%s ' "$p"; done)

# Explicit sources rather than `COPY . .` (docker:S6470); .dockerignore is an
# allowlist of the same paths.
COPY nextcloud_mcp_server/ nextcloud_mcp_server/
COPY packages/ packages/
COPY plugins/ plugins/

RUN uv sync --locked --no-dev --no-editable --no-cache \
    --extra semantic --extra postgres --extra observability \
    $(for p in $PLUGINS; do printf -- '--group plugin-%s ' "$p"; done)

ENV PYTHONUNBUFFERED=1
# Dump a Python + C-level traceback to stderr on a fatal native fault
# (SIGSEGV/SIGABRT/SIGFPE/SIGBUS). In-process native code -- pymupdf's
# classify/metadata open and embedded Qdrant -- can segfault the interpreter
# during indexing, and without faulthandler the container just exits 139/133
# with no logs (see issue #926). The handler is cheap and writes nothing in
# normal operation.
ENV PYTHONFAULTHANDLER=1
ENV VIRTUAL_ENV=/opt/venv
ENV PATH=/opt/venv/bin:$PATH
ENV TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata
# OTel HTTP instrumentation emits the old semconv (http.status_code) unless
# opted in. "http/dup" emits the stable keys (http.response.status_code,
# http.request.method) as well, so existing dashboards keep working. Set here,
# not in the chart, so every deployment gets it (Deck #1511).
ENV OTEL_SEMCONV_STABILITY_OPT_IN=http/dup

# Runtime directory: the settings.toml mount and data/ only. Pre-creating
# data/ with the right owner matters -- docker seeds a named volume's
# ownership from the image path, so a fresh volume comes up writable instead
# of root-owned 0755.
#
# A real account rather than a bare numeric USER: appuser gets a passwd
# entry, so getpwuid() resolves and HOME lands in /home/appuser instead of
# the base image's /root. No password and a nologin shell -- it is only ever
# switched to by the runtime, never logged into.
#
# The home directory is load-bearing, not cosmetic. /root is mode 0700
# root-owned, so a non-root process cannot even traverse it; huggingface_hub
# trips over that while resolving paths and fastembed's BM25 weight fetch
# dies with "Could not load model Qdrant/bm25 from any source", taking
# hybrid search's sparse vectors with it. Verified under a read-only root
# filesystem too, matching the chart's readOnlyRootFilesystem pods.
#
# uid 1000 / gid 0 reproduces what the helm chart already runs
# (runAsUser: 1000, no runAsGroup -> gid 0), so nothing about the pod
# changes. The venv stays root-owned: a compromised process parsing a
# hostile document cannot rewrite its own code.
RUN useradd --uid 1000 --gid 0 --create-home --home-dir /home/appuser \
    --shell /usr/sbin/nologin appuser \
 && passwd --lock appuser \
 && mkdir -p /app/data \
 && chown 1000:0 /app /app/data

WORKDIR /app
USER appuser

ENTRYPOINT ["/opt/venv/bin/nextcloud-mcp-server", "run", "--host", "0.0.0.0"]
