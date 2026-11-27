# Instant Cycle 4 / Workstream 5 — R5 image vulnerability review

Status: **review complete, no image change** (2026-11-11). The fresh scan found **no fixable
advisory**, so the approved R5 pattern had nothing to apply. The Dockerfile, the tests and the
Python dependencies are unchanged. No image was built, pushed or deleted, and no exception or
ignore entry was added. Owner instruction: "Review remaining Docker base-image vulnerabilities.
Implement approved safe image improvements. No blanket vulnerability allowlists. Document
remaining vulnerabilities individually."

Previous state: `docs/m10_r5_base_image_investigation.md` and
`docs/m10_r5_remaining_vulnerabilities.md` (both left unchanged).

## 1. Scanner and data

| | |
|---|---|
| Image scanned | `ecohomely-api:r5` (`sha256:7fe306c8650d…`): Debian 13.7, Python 3.12.16, pip removed |
| Base | `python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b` (pinned in the Dockerfile) |
| Scan path | `scripts/security/security_scan.py --checks image` (unchanged; empty Trivy ignore file; `security/vulnerability-exceptions.toml` unchanged) |
| Scanner | Trivy **0.76.1** (the version pinned in the script) |
| Trivy DB | **updated 2026-11-11 13:00:47 UTC**. Downloaded into a new, empty cache dir for this run, so no stale DB was reused. R5 used the DB of 2026-11-10 19:01 UTC. |
| Counting | the script's distinct (package, advisory) records, aliases merged. Unfixed findings are **not** hidden: no `--ignore-unfixed`, no ignore file. |

Independent cross-checks, outside Trivy (read-only, in throwaway `docker run --rm` containers of `ecohomely-api:r5`):

- `apt-get update && apt list --upgradable` against `trixie`, `trixie-updates` and `trixie-security`
  (the suites configured in the image) lists **nothing upgradable**. For every HIGH-affected
  package (`libsqlite3-0`, `util-linux`, `libncursesw6`, `libsystemd0`, `libacl1`, `perl-base`),
  `apt-cache policy` shows candidate = installed. So Debian has no newer build in those suites, and
  the "no fix" result is not a Trivy DB lag.
- `docker buildx imagetools inspect python:3.12-slim` still resolves to the pinned index digest
  `sha256:5e2bdb1b…` (linux/amd64 manifest `sha256:05a994d2…`). There is **no newer base digest**,
  so a re-pin is not possible.

## 2. Before / after

| | R5 (DB 2026-11-10 19:01) | Cycle 4 rescan of the same image (DB 2026-11-11 13:00) |
|---|---|---|
| Distinct findings | 201 | **201** |
| CRITICAL | 0 | 0 |
| HIGH (records / distinct advisories) | 47 / 11 | **47 / 11** |
| MEDIUM | 74 | 74 |
| LOW | 65 | 65 |
| UNKNOWN | 15 | 15 |
| With a Debian fix available | 0 | **0** |
| Secrets in image layers | 0 | 0 |

Advisory-by-advisory comparison (all 201 records, keyed by package + advisory):

- **Fixed upstream since R5: none.** No record gained a fixed version.
- **New: none.** No record was added.
- **Removed: none.**
- **Unchanged: all 201.** Severity, installed version and fixed version are the same in every record.

No candidate image was built: without a fixable advisory or a newer base digest, any build would
reproduce `ecohomely-api:r5`. There is no "after" image. The after column is the same image
rescanned on the newer DB.

## 3. Remaining HIGH advisories, one by one (there is no CRITICAL)

All 11 have Debian status "affected", except CVE-2026-9538 ("fix_deferred"). None has a fixed
version in trixie or trixie-security. The **runtime relevance** column is an **assessment by the
reviewer**, not a scanner result. It rests on the facts checked in the image (§4) and on how the
API is run: uvicorn as uid 10001, PostgreSQL only, no shell entry point, TLS terminated by the
platform.

| # | Advisory | Upstream / title (Trivy) | Affected binary packages in the image | Installed version | Fixed version | Status | Runtime relevance (assessment) |
|---|---|---|---|---|---|---|---|
| 1 | CVE-2026-76642 | util-linux: failed external mount helper still runs privileged X-mount post-hooks | bsdutils, libblkid1, liblastlog2-2, libmount1, libsmartcols1, libuuid1, login, mount, util-linux (9 records) | 2.41.5-0+deb13u1 (bsdutils `1:`-epoch; login `1:4.16.0-2+really2.41.5-0+deb13u1`) | none | affected | Low. Needs `mount` to be run; the API never calls it. `mount`/`umount` are setuid-root in the image, so a local attacker with code execution could reach it. That makes it a post-compromise escalation path, not an entry point. |
| 2 | CVE-2026-78408 | util-linux: `nsenter --join-cgroup` leaks root cgroup migration authority | same 9 | same | none | affected | Low. `nsenter` is not setuid, and uid 10001 cannot use it to gain privileges. The API never calls it. |
| 3 | CVE-2026-78409 | util-linux: X-mount.subdir detached-tree resolution escape | same 9 | same | none | affected | Low. Mount option handling; same reasoning as #1 (setuid `mount` is the only path). |
| 4 | CVE-2026-78410 | util-linux: restricted bind mounts do not pin the source (X-mount.owner…) | same 9 | same | none | affected | Low. Same as #1. |
| 5 | CVE-2026-119373 | SQLite: DoS via heap buffer overflow in FTS5 | libsqlite3-0 | 3.46.1-7+deb13u2 | none | affected | Low. Python's `_sqlite3` links it, but neither `/app` nor any dependency imports `sqlite3` at runtime. The only importers are SQLAlchemy's SQLite dialect modules, which load only for a `sqlite://` URL. The API uses PostgreSQL only. Exploiting it needs attacker-controlled SQL or database files. |
| 6 | CVE-2026-119374 | SQLite: code execution via corrupted FTS5 index | libsqlite3-0 | 3.46.1-7+deb13u2 | none | affected | Low. Same as #5 (needs an attacker-supplied database file). |
| 7 | CVE-2026-119379 | SQLite: code execution via crafted session changesets | libsqlite3-0 | 3.46.1-7+deb13u2 | none | affected | Low. Same as #5 (session extension, not used). |
| 8 | CVE-2025-69720 | ncurses: buffer overflow, possible code execution | libncursesw6, libtinfo6, ncurses-base, ncurses-bin | 6.5+20250216-2 | none | affected | Low. No terminal UI. Python's `_curses`/`readline` link it but are not imported by the API. Needs crafted terminfo or terminal input. |
| 9 | CVE-2026-16742 | systemd: systemd-homed local privilege escalation (missing home-record signature check) | libsystemd0, libudev1 | 257.13-1~deb13u1 | none | affected | Negligible. The vulnerable component, `systemd-homed`, is **not installed**: only the client libraries are, pulled in by util-linux, coreutils, apt and PAM. No systemd runs in the container. |
| 10 | CVE-2026-54369 | acl: symlink traversal privilege escalation via libacl functions | libacl1 | 2.3.2-2+b1 | none | affected | Low. Linked by coreutils, sed, tar and passwd. The API doesn't run them on attacker paths. It needs a privileged process walking an attacker-controlled tree. |
| 11 | CVE-2026-9538 | Perl Archive::Tar: DoS via crafted tar header | perl-base | 5.40.1-6+deb13u1 | none | **fix_deferred** | Negligible. Trivy matches the `perl` source package, but **Archive::Tar is not installed**: `perl-base` doesn't ship it, and `dpkg -S Archive/Tar.pm` finds nothing. The API never runs Perl. |

Record count: 9 × 4 (util-linux) + 3 (SQLite) + 4 (ncurses) + 2 (systemd) + 1 (acl) + 1 (perl) = **47**.

The MEDIUM / LOW / UNKNOWN records (154) are unchanged from R5. They are listed one by one in
`docs/m10_r5_remaining_vulnerabilities.md` ("Full list"), and that list is still accurate on the
2026-11-11 DB (§2: zero differences).

## 4. Facts checked in the image (read-only)

| Check | Result |
|---|---|
| Essential flag | Essential: `bsdutils`, `util-linux`, `ncurses-base`, `ncurses-bin`, `perl-base`. Not Essential: `mount` and `login` (both priority "required"), `libsqlite3-0`, `libncursesw6`, `libsystemd0`, `libudev1`, `libacl1`. |
| Reverse dependencies | `libsqlite3-0` ← `liblastlog2-2` ← `util-linux` (Essential). `libsystemd0` ← bsdutils, coreutils, libapt-pkg, PAM, util-linux. `libtinfo6` ← bash, readline, ncurses-bin, util-linux. **`mount`, `login`, `libncursesw6`: no installed reverse dependency.** |
| `apt-get -s remove` (simulation only) | `mount`: removes only `mount`. `libncursesw6`: removes only itself. `login`: apt warns "essential packages will be removed" (protected). `libsqlite3-0`: resolver error (it would break util-linux). |
| setuid-root binaries | `/usr/bin/su`, `mount`, `umount`, `newgrp`, `passwd`, `gpasswd`, `chfn`, `chsh` |
| Python links | `_sqlite3` → libsqlite3; `_curses`, `_curses_panel`, `readline` → ncursesw/tinfo |
| `sqlite3` importers | only `sqlalchemy/dialects/sqlite/{base,pysqlite}.py`. None in `/app`. |
| systemd-homed / Archive::Tar | both absent |
| Runtime user | uid 10001 (`ecohomely`), gid 999 |

## 5. What was changed, and why

**Nothing.** The approved R5 pattern allows only:

- (a) an exact-version upgrade of an affected package to Debian's **fixed** version, with a
  build-time version guard (like the existing `zlib1g` line); and
- (b) a re-pin to a newer `python:3.12-slim` digest on the same Python 3.12 line, if it reduces
  findings.

Neither precondition holds today:

- (a) no remaining advisory has a Debian fixed version, and `apt list --upgradable` is empty;
- (b) the tag still points at the pinned digest.

The existing guards stay as they are: the ca-certificates version check, the emSign G3 absence
checks, the exact `zlib1g` upgrade with its version test, and the pip removal checks. A copy of
the Dockerfile was **not** taken (step 3 didn't apply, and the file was not edited).

Not done, as instructed: no `.trivyignore`, allowlist or exception; no hiding of unfixed findings;
no package removal; no Python dependency or app code change.

## 6. Proposals that need an Owner decision (none implemented)

1. **Remove `mount` from the runtime image** (not Essential, no reverse dependency, simulation
   removes only it). Effect on this DB: −4 HIGH, −1 MEDIUM, −1 LOW records (201 → 195). It also
   removes the setuid-root `mount`/`umount` binaries, the only local path to advisories #1, #3
   and #4.
   - The advisories themselves stay open: the other 8 util-linux packages still carry them.
   - Risk: low. The API never mounts anything. The removal would need a build-time guard
     (`! dpkg -s mount`) and the usual verification (full suite, smoke test, scan).
   - This is a removal, not the approved upgrade pattern, so it needs explicit approval.
2. **Do not remove `login`, even though dpkg does not mark it Essential.** apt treats it as
   protected (`apt-get -s remove login` warns that essential packages would be removed). Removing
   it needs `--allow-remove-essential`, which is outside the approved pattern. Listed only so
   the Owner knows it was looked at.
3. **Remove `libncursesw6`** (not Essential, no reverse dependency). Effect: −1 HIGH, −1 LOW
   record (CVE-2025-69720 stays open via `libtinfo6`/`ncurses-*`). Side effect: Python's
   `curses` module stops importing (the API doesn't use it). It removes little, so the reviewer
   marks it **optional / low value**.
4. **Strip the setuid bit from the remaining setuid-root binaries** (`su`, `newgrp`, `passwd`,
   `gpasswd`, `chfn`, `chsh`, plus `mount`/`umount` if kept), as a defence-in-depth step for a
   container that never changes user after start. It does not change the scan count. It removes
   the local privilege-escalation surface that most of the HIGH OS advisories depend on.
5. **Not proposed:** removing `libsqlite3-0` (it would break util-linux, which is Essential), or
   any change to `bsdutils`, `util-linux`, `ncurses-base`, `ncurses-bin` or `perl-base`
   (all Essential).
6. **Unchanged from R5, still open:**
   - the remaining unfixed findings keep failing `security_scan.py`, because no exceptions exist
     (Owner instruction);
   - a re-scan / re-pin cadence is still needed: re-run this review on each new
     `python:3.12-slim` digest and each Debian DSA for an affected package;
   - the R5 investigation's options D (grouped, time-limited exceptions) and E (distroless) stay
     open, for the Owner to decide.

## 7. Reproduce

From the backend repository root (Git Bash). `TOOLS` holds the pinned `trivy.exe` (0.76.1).
`OUT` and `CACHE` must be new, empty directories, so the vulnerability DB is downloaded fresh.

```sh
TOOLS=<dir with bin/trivy.exe 0.76.1>
OUT=<new empty dir>/scan_r5
CACHE=<new empty dir>/trivy-cache
.venv/Scripts/python.exe scripts/security/security_scan.py --tools-dir "$TOOLS" \
    --reports-dir "$OUT" --checks image --image ecohomely-api:r5 --trivy-cache-dir "$CACHE"
# expected today: exit 1, "HIGH 0/47, MEDIUM 0/74, LOW 0/65, UNKNOWN 0/15", DB 2026-11-11T13:00:47Z

# Debian has nothing newer in trixie / trixie-updates / trixie-security:
docker run --rm --user 0 --entrypoint sh ecohomely-api:r5 -c \
  "apt-get update -qq && apt list --upgradable && apt-cache policy libsqlite3-0 util-linux libncursesw6 libsystemd0 libacl1 perl-base"

# The base tag still resolves to the pinned digest:
docker buildx imagetools inspect python:3.12-slim    # Digest: sha256:5e2bdb1b…

# Removal simulation for §6 (no change to any image):
docker run --rm --entrypoint sh ecohomely-api:r5 -c "apt-get -s remove mount; apt-get -s remove login; apt-get -s remove libncursesw6"
```

The comparison with R5 used the R5 report (`image.findings.json`, DB 2026-11-10) and the new
report. The records were keyed by (package, first advisory id) and compared on severity, installed
version and fixed version. Result: 0 added, 0 removed, 0 changed.

Dockerfile-reading tests, run against the unchanged Dockerfile as a sanity check:
`.venv/Scripts/python.exe -m pytest tests/test_tls_trust_store.py tests/test_m9a_production_hardening.py -q`
→ **59 passed, 1 skipped**. `scripts/ci/docker_smoke.sh` was not run, because no new image was built.

## 8. Limitations

- Counts depend on the Trivy DB of 2026-11-11 13:00 UTC. Debian advisories and fixes appear daily.
- Only `linux/amd64` was inspected.
- The runtime-relevance column and the proposals are assessments. They were not verified by
  exploitation or by a removal build.
