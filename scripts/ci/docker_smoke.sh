#!/usr/bin/env bash
# M9c.3.2: build the backend image locally and smoke-test it at runtime.
#
#   bash scripts/ci/docker_smoke.sh            # build + test
#   SKIP_BUILD=1 bash scripts/ci/docker_smoke.sh   # test an already built $IMAGE
#
# - Builds with the existing Dockerfile (unchanged). NEVER pushes: there is
#   no push, login or registry step anywhere in this script.
# - Verifies non-root execution: image USER is 10001, `id -u` in a one-off
#   container and in the running API container is 10001 (never 0).
# - Reports the image's Python version (expected 3.12.4; a difference is a
#   WARNING only — the base image is not changed by CI).
# - Verifies the image ships only the app (no .env, tests, docs, deploy, .git).
# - Starts a DISPOSABLE PostgreSQL 16 container on a private Docker network
#   created by this run (no host port published, data on tmpfs), checks its
#   database identity, then:
#     API up before migration -> /health 200, /ready 503 (schema not_migrated)
#     one-off `alembic upgrade head` container -> /ready 200, schema ok
#     Docker HEALTHCHECK reports `healthy`.
# - Cleans up ONLY the containers and network it created (unique run id and
#   label), on success and on failure. The built image tag is left in place.
#
# All credentials below are throwaway values for the disposable container.
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: do not rewrite /app etc.

BACKEND_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$BACKEND_ROOT"

IMAGE="${IMAGE:-ecohomely-api:ci}"
# Same multi-arch digest as the CI service container (.github/workflows/ci.yml).
PG_IMAGE="${PG_IMAGE:-postgres:16@sha256:ca0bd484cb98bf4b24eb1010e73fb3fcbd6714d240fbc1a10eea5b7dbecb641d}"
EXPECTED_PYTHON="3.12.4"
EXPECTED_UID="10001"
RUN_ID="$(date +%s)-$RANDOM$RANDOM"
LABEL="ecohomely.ci.smoke=${RUN_ID}"
NET="ecohomely-ci-smoke-${RUN_ID}"
PG="ecohomely-ci-smoke-pg-${RUN_ID}"
API="ecohomely-ci-smoke-api-${RUN_ID}"
PG_DB="ecohomely_e2e_smoke"
PG_USER="smoke"
PG_PASSWORD="smoke-throwaway"
DB_URL="postgresql+psycopg://${PG_USER}:${PG_PASSWORD}@${PG}:5432/${PG_DB}"
REPORT_DIR="${CI_REPORTS_DIR:-}"
failures=0
warnings=0

log()  { printf '[smoke] %s\n' "$*"; }
pass() { printf '[smoke] PASS: %s\n' "$*"; }
fail() { printf '[smoke] FAIL: %s\n' "$*"; failures=$((failures + 1)); }
warn() { printf '[smoke] WARNING: %s\n' "$*"; warnings=$((warnings + 1)); }

cleanup() {
  local code=$?
  if [ -n "$REPORT_DIR" ] && docker container inspect "$API" >/dev/null 2>&1; then
    mkdir -p "$REPORT_DIR"
    docker logs "$API" > "$REPORT_DIR/docker_smoke_api.log" 2>&1 || true
  fi
  # Remove only what this run created, identified by exact name AND label.
  for c in "$API" "$PG"; do
    if [ "$(docker container inspect -f '{{index .Config.Labels "ecohomely.ci.smoke"}}' "$c" 2>/dev/null)" = "$RUN_ID" ]; then
      docker rm -f "$c" >/dev/null 2>&1 && log "removed container $c"
    fi
  done
  if [ "$(docker network inspect -f '{{index .Labels "ecohomely.ci.smoke"}}' "$NET" 2>/dev/null)" = "$RUN_ID" ]; then
    docker network rm "$NET" >/dev/null 2>&1 && log "removed network $NET"
  fi
  exit "$code"
}
trap cleanup EXIT

http_status() { curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$1" || true; }
http_body()   { curl -s --max-time 5 "$1" || true; }

# --- build -------------------------------------------------------------------
if [ "${SKIP_BUILD:-0}" != "1" ]; then
  log "building $IMAGE (local only, never pushed)"
  docker build --pull -t "$IMAGE" .
  pass "image built: $IMAGE ($(docker image inspect -f '{{.Id}}' "$IMAGE"))"
fi

# --- static image checks -----------------------------------------------------
user="$(docker image inspect -f '{{.Config.User}}' "$IMAGE")"
if [ "$user" = "$EXPECTED_UID" ]; then pass "image USER is $user"
else fail "image USER is '$user', expected $EXPECTED_UID"; fi

uid="$(docker run --rm --label "$LABEL" --entrypoint id "$IMAGE" -u | tr -d '\r')"
if [ "$uid" = "$EXPECTED_UID" ]; then pass "one-off container runs as uid $uid (non-root)"
else fail "one-off container runs as uid '$uid', expected $EXPECTED_UID"; fi

pyver="$(docker run --rm --label "$LABEL" --entrypoint python "$IMAGE" -c 'import platform; print(platform.python_version())' | tr -d '\r')"
if [ "$pyver" = "$EXPECTED_PYTHON" ]; then pass "image Python $pyver"
else warn "image Python is $pyver, CI pins $EXPECTED_PYTHON (base image left unchanged by design)"; fi

contents="$(docker run --rm --label "$LABEL" --entrypoint python "$IMAGE" -c 'import os; print(" ".join(sorted(os.listdir("/app"))))' | tr -d '\r')"
expected_contents="alembic alembic.ini app constraints.txt requirements.txt"
if [ "$contents" = "$expected_contents" ]; then pass "/app contains only: $contents"
else fail "/app contains '$contents', expected '$expected_contents'"; fi

leaks="$(docker run --rm --label "$LABEL" --entrypoint python "$IMAGE" -c '
import os
hits = []
for root, dirs, files in os.walk("/app"):
    for name in files + dirs:
        if name == ".env" or name.startswith(".env.") or name in (".git", "tests", "docs", "deploy") \
                or name.endswith((".pem", ".key", ".jks", ".keystore")):
            hits.append(os.path.join(root, name))
print(" ".join(hits))' | tr -d '\r')"
if [ -z "$leaks" ]; then pass "no .env, key material, tests, docs, deploy or .git in /app"
else fail "unexpected files in image: $leaks"; fi

# GPG_KEY is set by the official python base image: the PUBLIC fingerprint of
# the CPython release signing key (used to verify the source build). It is
# the only exact name exempted; every other credential-like name fails.
env_names="$(docker image inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$IMAGE" | cut -d= -f1 | tr -d '\r' | grep -v '^$' || true)"
suspicious="$(echo "$env_names" | grep -vx 'GPG_KEY' | grep -Ei 'PASSWORD|SECRET|TOKEN|_KEY|CONNECTION_STRING|DATABASE_URL|SAS' || true)"
if [ -n "$suspicious" ]; then
  fail "image environment declares a credential-like variable: $(echo "$suspicious" | tr '\n' ' ')"
else pass "image environment has no credential-like variables ($(echo "$env_names" | tr '\n' ' '))"; fi

# Instant Cycle 5 / D9: no setuid/setgid file anywhere on the root filesystem,
# the `mount` package is gone, and the two libraries the Owner kept are present.
privileged="$(docker run --rm --label "$LABEL" --user 0 --entrypoint sh "$IMAGE" -c \
  'find / -xdev -perm /6000 -type f 2>/dev/null' | tr -d '\r' || true)"
if [ -z "$privileged" ]; then pass "no setuid/setgid files in the image (D9)"
else fail "setuid/setgid files in the image: $(echo "$privileged" | tr '\n' ' ')"; fi
pkgs="$(docker run --rm --label "$LABEL" --entrypoint sh "$IMAGE" -c \
  'for p in mount libncursesw6 libsqlite3-0; do printf "%s=%s\n" "$p" "$(dpkg-query -W -f="\${Status}" "$p" 2>/dev/null)"; done' | tr -d '\r')"
if echo "$pkgs" | grep -q '^mount=install ok installed$'; then fail "the mount package is still installed (D9)"
elif [ "$(echo "$pkgs" | grep -c '=install ok installed$')" = "2" ]; then
  pass "mount package removed; libncursesw6 and libsqlite3-0 kept (D9)"
else fail "unexpected package state: $(echo "$pkgs" | tr '\n' ' ')"; fi

# --- disposable PostgreSQL ---------------------------------------------------
docker network create --label "$LABEL" "$NET" >/dev/null && log "created network $NET"
docker run -d --name "$PG" --label "$LABEL" --network "$NET" \
  -e POSTGRES_USER="$PG_USER" -e POSTGRES_PASSWORD="$PG_PASSWORD" -e POSTGRES_DB="$PG_DB" \
  --tmpfs /var/lib/postgresql/data:rw "$PG_IMAGE" >/dev/null
log "started disposable PostgreSQL $PG (no published port, tmpfs data)"
for _ in $(seq 1 60); do
  docker exec "$PG" pg_isready -U "$PG_USER" -d "$PG_DB" -h 127.0.0.1 >/dev/null 2>&1 && break
  sleep 1
done
identity="$(docker exec "$PG" psql -U "$PG_USER" -d "$PG_DB" -h 127.0.0.1 -tAc \
  "SELECT current_database() || ' ' || current_setting('server_version_num')" 2>/dev/null | tr -d '\r' || true)"
db_name="${identity%% *}"; pg_ver="${identity##* }"
if [ "$db_name" != "$PG_DB" ] || [ "$(docker container inspect -f '{{index .Config.Labels "ecohomely.ci.smoke"}}' "$PG")" != "$RUN_ID" ]; then
  fail "disposable database identity not verified (got '$identity'); stopping before any migration"
  exit 1
fi
pass "disposable database verified: $db_name in container $PG (server_version_num $pg_ver)"
[ "$((pg_ver / 10000))" = "16" ] || fail "PostgreSQL major is $((pg_ver / 10000)), expected 16"

# --- API container -----------------------------------------------------------
docker run -d --name "$API" --label "$LABEL" --network "$NET" -p 127.0.0.1::8000 \
  -e APP_ENV=development -e DATABASE_URL="$DB_URL" -e LOG_LEVEL=INFO "$IMAGE" >/dev/null
port="$(docker port "$API" 8000/tcp | head -n1 | sed 's/.*://' | tr -d '\r')"
BASE="http://127.0.0.1:${port}"
log "started API $API on $BASE"

status=""
for _ in $(seq 1 60); do
  status="$(http_status "$BASE/health")"
  [ "$status" = "200" ] && break
  sleep 1
done
health="$(http_body "$BASE/health")"
if [ "$status" = "200" ] && echo "$health" | grep -q '"database":"ok"'; then
  pass "GET /health -> 200 $health"
else fail "GET /health -> $status $health"; fi

ready_status="$(http_status "$BASE/ready")"; ready_body="$(http_body "$BASE/ready")"
if [ "$ready_status" = "503" ] && echo "$ready_body" | grep -q '"schema":"not_migrated"'; then
  pass "GET /ready before migration -> 503 $ready_body"
else fail "GET /ready before migration -> $ready_status $ready_body (expected 503, schema not_migrated)"; fi

# --- migrate the disposable database with the image (one-off job) -----------
log "running one-off migration container: alembic upgrade head"
if docker run --rm --label "$LABEL" --network "$NET" -e DATABASE_URL="$DB_URL" "$IMAGE" alembic upgrade head >/dev/null 2>&1; then
  pass "alembic upgrade head inside the image"
else
  fail "alembic upgrade head inside the image"
fi

ready_status="$(http_status "$BASE/ready")"; ready_body="$(http_body "$BASE/ready")"
if [ "$ready_status" = "200" ] && echo "$ready_body" | grep -q '"status":"ready"'; then
  pass "GET /ready after migration -> 200 $ready_body"
else fail "GET /ready after migration -> $ready_status $ready_body"; fi

run_uid="$(docker exec "$API" id -u | tr -d '\r')"
if [ "$run_uid" = "$EXPECTED_UID" ]; then pass "running API process uid $run_uid (non-root)"
else fail "running API process uid '$run_uid'"; fi

# Docker HEALTHCHECK: interval 30s, start period 20s (Dockerfile).
hc=""
for _ in $(seq 1 30); do
  hc="$(docker container inspect -f '{{.State.Health.Status}}' "$API" 2>/dev/null | tr -d '\r')"
  [ "$hc" = "healthy" ] && break
  [ "$(docker container inspect -f '{{.State.Running}}' "$API")" = "true" ] || break
  sleep 5
done
if [ "$hc" = "healthy" ]; then pass "Docker HEALTHCHECK status: healthy"
else fail "Docker HEALTHCHECK status: '$hc'"; fi

if docker logs "$API" 2>&1 | grep -Fq "$PG_PASSWORD"; then
  fail "API logs contain the database password"
else pass "API logs do not contain the database password"; fi

log "summary: failures=$failures warnings=$warnings"
if [ "$failures" -eq 0 ]; then log "RESULT: OK"
else log "RESULT: FAILED"; fi
[ "$failures" -eq 0 ]
