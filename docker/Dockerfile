# syntax=docker/dockerfile:1

# ---- builder: resolve and install dependencies into an isolated venv ----
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder

# Pinned uv release so dependency resolution is reproducible across rebuilds.
COPY --from=ghcr.io/astral-sh/uv:0.9.24 /uv /usr/local/bin/uv

# UV_LINK_MODE=copy avoids hardlink warnings when the cache and target differ.
# UV_PYTHON_DOWNLOADS=never forces use of the interpreter from the base image.
ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /build

# Copy only the dependency manifests first so this layer stays cached when
# application code changes but dependencies do not.
COPY src/pyproject.toml src/uv.lock ./

# --frozen fails the build if uv.lock is out of sync with pyproject.toml,
# guaranteeing the image is built against pinned, reproducible versions.
RUN uv sync --frozen --no-dev

# ---- rclone: build the pinned release from source ----
#
# The published rclone 1.76.1 is linked with golang.org/x/net v0.62.0
# (CVE-2026-97044, CVE-2026-97047). The patch raises that module to v0.64.0 in
# go.mod and go.sum, together with the golang.org/x modules it requires; the
# source itself is not changed. Copy the published binary again
# (`COPY --from=rclone/rclone:<version>`) once an rclone release is built with
# golang.org/x/net v0.64.0 or later.
#
# The binary is cross-compiled on the build platform. The build is
# reproducible: the same pins give the same file.
FROM --platform=$BUILDPLATFORM golang:1.27.5-trixie@sha256:0927a69e8e51ee2a7c8a9eebd81faf0dc9b363f3192a7e84f8c9b41635565f3c AS rclone

ARG RCLONE_VERSION=v1.76.1
ARG RCLONE_COMMIT=90b51bb9bccc1df9ab0edb9524b30345315ab00b

WORKDIR /src

# The build stops when the tag does not name the pinned commit.
RUN git init -q \
    && git fetch -q --depth 1 https://github.com/rclone/rclone.git \
        "refs/tags/${RCLONE_VERSION}:refs/tags/${RCLONE_VERSION}" \
    && test "$(git rev-parse "${RCLONE_VERSION}^{commit}")" = "${RCLONE_COMMIT}" \
    && git -c advice.detachedHead=false checkout -q "${RCLONE_COMMIT}"

COPY docker/rclone-x-net.patch /tmp/rclone-x-net.patch

# go.sum pins every module; -mod=readonly refuses any other version.
RUN git apply /tmp/rclone-x-net.patch \
    && go mod download \
    && go mod verify

ARG TARGETOS TARGETARCH
RUN CGO_ENABLED=0 GOOS=${TARGETOS} GOARCH=${TARGETARCH} \
    go build -mod=readonly -trimpath \
        -ldflags "-s -X github.com/rclone/rclone/fs.Version=${RCLONE_VERSION}-papaia" \
        -o /out/rclone .

# ---- runtime: minimal image with the venv, rclone, and the application ----
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime

# PATH puts the venv first; the two PYTHON* vars keep the container quiet and
# stateless (no .pyc files, unbuffered stdout for predictable log capture).
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH"

# rclone runs as a subprocess at the start of each ingestion run, inside the
# run's causal chain. Copying the pinned static binary keeps source
# synchronisation reproducible with the image itself.
COPY --from=rclone /out/rclone /usr/local/bin/rclone
COPY --from=rclone /src/COPYING /usr/share/licenses/rclone/COPYING

# Debian security fixes the base image does not carry yet, each raised to
# exactly the fixed version (nothing else is upgraded):
#   libzstd1                 1.5.7+dfsg-1+deb13u1  CVE-2026-124851
#   libssl3t64               3.5.10-1~deb13u1      CVE-2026-107494, CVE-2026-124709 (DSA-6682-1)
#   openssl                  3.5.10-1~deb13u1      CVE-2026-107494, CVE-2026-124709 (DSA-6682-1)
#   openssl-provider-legacy  3.5.10-1~deb13u1      CVE-2026-107494, CVE-2026-124709 (DSA-6682-1)
#   libc6                    2.41-12+deb13u6       CVE-2026-136270 and seven lower glibc CVEs
#   libc-bin                 2.41-12+deb13u6       CVE-2026-136270 and seven lower glibc CVEs
#   login.defs               1:4.17.5-0+deb13u1    CVE-2026-135901, CVE-2026-150246 (DSA-6714-1)
#   passwd                   1:4.17.5-0+deb13u1    CVE-2026-135901, CVE-2026-150246 (DSA-6714-1)
# Drop a line once the python:3.12-slim base ships the version itself.
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade \
        libzstd1=1.5.7+dfsg-1+deb13u1 \
        libssl3t64=3.5.10-1~deb13u1 \
        openssl=3.5.10-1~deb13u1 \
        openssl-provider-legacy=3.5.10-1~deb13u1 \
        libc6=2.41-12+deb13u6 \
        libc-bin=2.41-12+deb13u6 \
        login.defs=1:4.17.5-0+deb13u1 \
        passwd=1:4.17.5-0+deb13u1 \
    && rm -rf /var/lib/apt/lists/*

# The ingester needs no root capabilities; run it as an unprivileged user.
#
# The uid is fixed rather than system-assigned so that the ownership of the
# /data volumes is predictable. The config bundle under /config is read-only for
# the service: it reads the catalog files and writes nothing there.
#
# The /data mount points are pre-created so named volumes inherit their
# ownership on first use, and made group-writable so a deployment that runs the
# container under another uid can still write to them.
ARG APP_UID=1000
ARG APP_GID=1000
RUN groupadd --gid ${APP_GID} app \
    && useradd --uid ${APP_UID} --gid ${APP_GID} --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /data/cache /data/state /data/local \
    && chown -R app:app /data \
    && chmod -R 0775 /data

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY src/ /app/

USER app

# Ownership marker read by the MCP Registry at publish time; the value MUST
# equal the `name` field in server.json or the publish is rejected.
LABEL io.modelcontextprotocol.server.name="de.fidonis/qdrant-ingest"

# REST control plane and MCP endpoint share one port (see QI_HTTP_PORT).
EXPOSE 8300

# /health is auth-exempt. sh -c lets the healthcheck read QI_HTTP_PORT at
# runtime so the check stays correct when the port is changed.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["sh", "-c", "python -c 'import urllib.request,os,sys; sys.exit(0 if urllib.request.urlopen(\"http://localhost:\"+os.environ.get(\"QI_HTTP_PORT\",\"8300\")+\"/health\",timeout=3).status==200 else 1)'"]

# main.py resolves its flat imports relative to /app.
CMD ["python", "main.py"]
