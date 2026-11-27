#!/usr/bin/env bash
# M9c.3.3: install the pinned security scanners on a Linux x86-64 CI runner.
#
#   bash install_tools.sh TOOLS_DIR [gitleaks] [osv-scanner] [trivy] [pip-audit]
#
# Every binary is the official GitHub release asset, verified against the
# SHA-256 recorded below BEFORE it is extracted or executed (values taken from
# each release's published checksum file and cross-checked with GitHub's asset
# digest on 2026-11-09). A mismatch stops the install. pip-audit goes into its
# own virtual environment inside TOOLS_DIR with exact versions
# (tool-constraints.txt); it is never added to the application's dependencies.
# Nothing is installed system-wide and nothing uses sudo.
set -euo pipefail

TOOLS_DIR="${1:?usage: install_tools.sh TOOLS_DIR [tool ...]}"
shift
TOOLS=("$@")
[ "${#TOOLS[@]}" -gt 0 ] || TOOLS=(gitleaks osv-scanner trivy pip-audit)
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

GITLEAKS_URL="https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz"
GITLEAKS_SHA256="551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
OSV_URL="https://github.com/google/osv-scanner/releases/download/v2.7.0/osv-scanner_linux_amd64"
OSV_SHA256="160c6253e2922e9e0a6a9771c5c4c40a4b3c6090b34a3cdd5e80c96cc2e4218b"
TRIVY_URL="https://github.com/aquasecurity/trivy/releases/download/v0.76.1/trivy_0.76.1_Linux-64bit.tar.gz"
TRIVY_SHA256="c7cbe3137fb8a48a17574bede3dd6beb16742d1e9772929940fc90082c39d9c0"
PIP_AUDIT_VERSION="2.10.1"

[ "$(uname -s)-$(uname -m)" = "Linux-x86_64" ] || { echo "install_tools.sh supports Linux x86-64 only" >&2; exit 2; }
mkdir -p "$TOOLS_DIR/bin" "$TOOLS_DIR/downloads"

fetch() {  # url sha256 -> verified file path on stdout
  local url="$1" want="$2" dir file got
  dir="$(mktemp -d "$TOOLS_DIR/downloads/dl.XXXXXX")"   # one empty directory per download
  file="$dir/$(basename "$url")"
  curl --proto '=https' --tlsv1.2 -sSfL --retry 3 -o "$file" "$url"
  got="$(sha256sum "$file" | cut -d' ' -f1)"
  if [ "$got" != "$want" ]; then
    echo "CHECKSUM MISMATCH for $(basename "$url"): got $got, want $want" >&2
    rm -rf "$dir"
    exit 3
  fi
  echo "verified $(basename "$url") sha256:$got" >&2
  printf '%s\n' "$file"
}

for tool in "${TOOLS[@]}"; do
  case "$tool" in
    gitleaks)
      f="$(fetch "$GITLEAKS_URL" "$GITLEAKS_SHA256")"
      tar -xzf "$f" -C "$TOOLS_DIR/bin" gitleaks
      ;;
    osv-scanner)
      f="$(fetch "$OSV_URL" "$OSV_SHA256")"
      install -m 0755 "$f" "$TOOLS_DIR/bin/osv-scanner"
      ;;
    trivy)
      f="$(fetch "$TRIVY_URL" "$TRIVY_SHA256")"
      tar -xzf "$f" -C "$TOOLS_DIR/bin" trivy
      ;;
    pip-audit)
      python3 -m venv "$TOOLS_DIR/pip-audit-venv"
      "$TOOLS_DIR/pip-audit-venv/bin/python" -m pip install --quiet --disable-pip-version-check \
        "pip-audit==${PIP_AUDIT_VERSION}" -c "$HERE/tool-constraints.txt"
      ;;
    *) echo "unknown tool: $tool" >&2; exit 2 ;;
  esac
done
rm -rf "$TOOLS_DIR/downloads"

for tool in "${TOOLS[@]}"; do
  case "$tool" in
    gitleaks) "$TOOLS_DIR/bin/gitleaks" version ;;
    osv-scanner) "$TOOLS_DIR/bin/osv-scanner" --version | head -n1 ;;
    trivy) "$TOOLS_DIR/bin/trivy" --version | head -n1 ;;
    pip-audit) "$TOOLS_DIR/pip-audit-venv/bin/pip-audit" --version ;;
  esac
done
