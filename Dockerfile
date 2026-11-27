# ECOHOMELY backend API (Phase 2.5E). Built for Azure Container Apps; no
# secrets or .env are baked in — configuration comes from the environment
# (Container App settings / Key Vault references). Runs as a non-root user.
#
#   docker build -t ecohomely-api:local .
#   migrations (a separate one-off job):  alembic upgrade head
# Phase 2.10: pinned to the verified multi-arch index digest of python:3.12-slim.
# M10/R5 (Owner-approved 2026-11-11): re-pinned from a6e34c59… (2026-10-06) to
# the refreshed index digest (image created 2026-11-05: Debian 13.7, Python
# 3.12.16, apt 3.0.4, liblzma5 deb13u2, ca-certificates 20250419+deb13u1).
# To update: `docker buildx imagetools inspect python:3.12-slim`.
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# M10/R5: the refreshed base already ships the fixed ca-certificates
# (DSA-6572-1), so the R2 upgrade is gone; its checks stay: the build fails if
# the compromised "emSign ECC Root CA - G3" is in the OS trust store (stdlib
# urllib: Entra JWKS, evidence ops). zlib1g (DSA-6613-1 / CVE-2026-76844, HIGH)
# is not yet fixed in any base digest: exactly the fixed version is installed
# from trixie-security (no general upgrade), and the build fails otherwise.
# Drop the zlib1g line at the next re-pin whose base ships it.
RUN test "$(dpkg-query -W -f='${Version}' ca-certificates)" = "20250419+deb13u1" \
 && test ! -e /usr/share/ca-certificates/mozilla/emSign_ECC_Root_CA_-_G3.crt \
 && test ! -e /etc/ssl/certs/emSign_ECC_Root_CA_-_G3.pem \
 && apt-get update \
 && apt-get install -y --no-install-recommends --only-upgrade "zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1" \
 && rm -rf /var/lib/apt/lists/* \
 && test "$(dpkg-query -W -f='${Version}' zlib1g)" = "1:1.3.dfsg+really1.3.1-1+deb13u1"

WORKDIR /app
# Phase 2.9F: exact versions from constraints.txt (the ones the suite passed with).
# M10/R5: pip is a build-time tool only (the API never runs it; it is not in
# requirements.txt). It is removed once the requirements are installed, which
# clears its six advisories from the runtime image; the build fails if any
# pip module or entry script is left. No pip inside the running container.
COPY requirements.txt constraints.txt ./
RUN pip install -r requirements.txt -c constraints.txt \
 && python -m pip uninstall -y pip \
 && test ! -e /usr/local/bin/pip && test ! -e /usr/local/bin/pip3 && test ! -e /usr/local/bin/pip3.12 \
 && python -c "import importlib.util, sys; sys.exit(importlib.util.find_spec('pip') is not None)"

COPY alembic.ini .
COPY alembic ./alembic
COPY app ./app

RUN useradd --system --uid 10001 --no-create-home ecohomely

# Instant Cycle 5 / D9 (Owner-approved 2026-11-12): attack-surface reduction.
# 1. Remove the `mount` package (not Essential, no reverse dependency; the API
#    never mounts anything). It takes the setuid-root mount/umount binaries and
#    its util-linux advisory records with it.
# 2. Strip setuid/setgid from the remaining 9 of the 11 identified binaries:
#    the container runs as uid 10001 and never changes user. An explicit list,
#    so a moved binary fails the build instead of being silently skipped.
# Guards: the build fails if `mount` is still installed or if ANY setuid/setgid
# file remains on the root filesystem. libncursesw6 and libsqlite3-0 stay
# (Owner instruction; Python's _sqlite3 links libsqlite3). No exceptions.
RUN apt-get purge -y mount \
 && chmod u-s,g-s /usr/bin/su /usr/bin/newgrp /usr/bin/passwd /usr/bin/gpasswd /usr/bin/chfn /usr/bin/chsh \
                  /usr/sbin/unix_chkpwd /usr/bin/expiry /usr/bin/chage \
 && ! dpkg-query -W -f='${Status}' mount 2>/dev/null | grep -q "install ok installed" \
 && test ! -e /usr/bin/mount && test ! -e /usr/bin/umount \
 && test -z "$(find / -xdev -perm /6000 -type f 2>/dev/null)" \
 && dpkg-query -W libncursesw6 libsqlite3-0 >/dev/null
USER 10001

EXPOSE 8000
# Phase 2.7: liveness for `docker run` / Compose. /health answers 200 while the
# API runs; database connectivity is reported in its body, not as a failure.
# Phase 2.9A: platform probes — liveness -> GET /health; readiness and startup
# -> GET /ready (503 until the database answers, is migrated to this image's
# head and, in production, identity and evidence storage are configured).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3     CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]
# The platform terminates TLS in front of the app and forwards the client's
# scheme and address. M9a: those headers are trusted ONLY from the addresses
# in FORWARDED_ALLOW_IPS (read by uvicorn; IPs or CIDR ranges, comma-
# separated). The image default trusts no proxy but itself; each deployment
# sets its ingress range. Never a wildcard in production
# (`python -m app.core.config_check` refuses it).
ENV FORWARDED_ALLOW_IPS=127.0.0.1,::1
CMD ["sh", "-c", "exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port \"${PORT:-8000}\" --proxy-headers"]
