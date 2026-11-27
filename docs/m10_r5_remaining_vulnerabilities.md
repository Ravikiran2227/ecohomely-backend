# R5 image: remaining vulnerabilities for Owner review

- Image: `ecohomely-api:r5` (`sha256:7fe306c8650d…`), Debian 13.7, Python 3.12.16, pip removed
- Scanner: Trivy 0.76.1, DB updated 2026-11-10 19:01 UTC, via `scripts/security/security_scan.py --checks image`
- Distinct (package, advisory) findings: **201**; fix available: **0**; no exceptions applied
- By severity: HIGH 47, MEDIUM 74, LOW 65, UNKNOWN 15
- Every finding is a Debian OS package with no fixed version in trixie or trixie-security on the DB date (Debian status: 199 "affected", 2 "fix_deferred").

## The 47 HIGH findings are 11 distinct advisories

| Advisory | Upstream | Affected binary packages in the image | Runtime relevance for the API |
|---|---|---|---|
| CVE-2026-76642, CVE-2026-78408, CVE-2026-78409, CVE-2026-78410 | util-linux (mount helpers, nsenter) | bsdutils, libblkid1, liblastlog2-2, libmount1, libsmartcols1, libuuid1, login, mount, util-linux (9 × 4 = 36 records) | The API runs as uid 10001 and never calls mount, nsenter or login |
| CVE-2026-119373, CVE-2026-119374, CVE-2026-119379 | SQLite | libsqlite3-0 | Python `sqlite3` is linked but the API uses PostgreSQL only |
| CVE-2025-69720 | ncurses | libncursesw6, libtinfo6, ncurses-base, ncurses-bin | No terminal UI in the API |
| CVE-2026-16742 | systemd | libsystemd0, libudev1 | No systemd in the container |
| CVE-2026-54369 | acl | libacl1 | Linked by coreutils; not called by the API |
| CVE-2026-9538 | Perl | perl-base | Debian base dependency; not called by the API |

The runtime-relevance column is an assessment, not a scanner result. No exception has been added (Owner instruction). There are 89 distinct advisory IDs across all 201 package records.

## Summary by binary package

| Package | Binary | HIGH | MEDIUM | LOW | UNKNOWN | Total |
|---|---|---|---|---|---|---|
| bsdutils | bsdutils | 4 | 1 | 1 | 0 | 6 |
| libblkid1 | libblkid1 | 4 | 1 | 1 | 0 | 6 |
| liblastlog2-2 | liblastlog2-2 | 4 | 1 | 1 | 0 | 6 |
| libmount1 | libmount1 | 4 | 1 | 1 | 0 | 6 |
| libsmartcols1 | libsmartcols1 | 4 | 1 | 1 | 0 | 6 |
| libuuid1 | libuuid1 | 4 | 1 | 1 | 0 | 6 |
| login | login | 4 | 1 | 1 | 0 | 6 |
| mount | mount | 4 | 1 | 1 | 0 | 6 |
| util-linux | util-linux | 4 | 1 | 1 | 0 | 6 |
| libsqlite3-0 | libsqlite3-0 | 3 | 8 | 3 | 0 | 14 |
| libsystemd0 | libsystemd0 | 1 | 1 | 5 | 0 | 7 |
| libudev1 | libudev1 | 1 | 1 | 5 | 0 | 7 |
| perl-base | perl-base | 1 | 2 | 1 | 0 | 4 |
| libacl1 | libacl1 | 1 | 1 | 0 | 0 | 2 |
| libncursesw6 | libncursesw6 | 1 | 0 | 1 | 0 | 2 |
| libtinfo6 | libtinfo6 | 1 | 0 | 1 | 0 | 2 |
| ncurses-base | ncurses-base | 1 | 0 | 1 | 0 | 2 |
| ncurses-bin | ncurses-bin | 1 | 0 | 1 | 0 | 2 |
| libc-bin | libc-bin | 0 | 14 | 8 | 0 | 22 |
| libc6 | libc6 | 0 | 14 | 8 | 0 | 22 |
| gcc-14-base | gcc-14-base | 0 | 5 | 1 | 0 | 6 |
| libgcc-s1 | libgcc-s1 | 0 | 5 | 1 | 0 | 6 |
| libstdc++6 | libstdc++6 | 0 | 5 | 1 | 0 | 6 |
| libssl3t64 | libssl3t64 | 0 | 0 | 0 | 5 | 5 |
| openssl | openssl | 0 | 0 | 0 | 5 | 5 |
| openssl-provider-legacy | openssl-provider-legacy | 0 | 0 | 0 | 5 | 5 |
| tar | tar | 0 | 3 | 2 | 0 | 5 |
| coreutils | coreutils | 0 | 0 | 4 | 0 | 4 |
| login.defs | login.defs | 0 | 0 | 3 | 0 | 3 |
| passwd | passwd | 0 | 0 | 3 | 0 | 3 |
| dash | dash | 0 | 0 | 2 | 0 | 2 |
| apt | apt | 0 | 0 | 1 | 0 | 1 |
| bash | bash | 0 | 0 | 1 | 0 | 1 |
| diffutils | diffutils | 0 | 0 | 1 | 0 | 1 |
| libapt-pkg7.0 | libapt-pkg7.0 | 0 | 0 | 1 | 0 | 1 |
| libattr1 | libattr1 | 0 | 1 | 0 | 0 | 1 |
| libbz2-1.0 | libbz2-1.0 | 0 | 1 | 0 | 0 | 1 |
| libpam-modules | libpam-modules | 0 | 1 | 0 | 0 | 1 |
| libpam-modules-bin | libpam-modules-bin | 0 | 1 | 0 | 0 | 1 |
| libpam-runtime | libpam-runtime | 0 | 1 | 0 | 0 | 1 |
| libpam0g | libpam0g | 0 | 1 | 0 | 0 | 1 |
| sysvinit-utils | sysvinit-utils | 0 | 0 | 1 | 0 | 1 |

## HIGH findings (all unfixed)

| Package | Installed | Advisory | Debian status | Title |
|---|---|---|---|---|
| bsdutils | `1:2.41.5-0+deb13u1` | CVE-2026-76642 | affected | util-linux: util-linux: failed external mount helper still runs privileged X-mount post-hooks |
| bsdutils | `1:2.41.5-0+deb13u1` | CVE-2026-78408 | affected | util-linux: util-linux: nsenter --join-cgroup leaks root cgroup migration authority |
| bsdutils | `1:2.41.5-0+deb13u1` | CVE-2026-78409 | affected | util-linux: util-linux: X-mount.subdir detached-tree resolution can escape via intermediate symlinks |
| bsdutils | `1:2.41.5-0+deb13u1` | CVE-2026-78410 | affected | util-linux: util-linux: restricted bind mounts do not pin the source, allowing X-mount.owner/group/mode redire |
| libacl1 | `2.3.2-2+b1` | CVE-2026-54369 | affected | acl: Symlink traversal privilege escalation via libacl functions |
| libblkid1 | `2.41.5-0+deb13u1` | CVE-2026-76642 | affected | util-linux: util-linux: failed external mount helper still runs privileged X-mount post-hooks |
| libblkid1 | `2.41.5-0+deb13u1` | CVE-2026-78408 | affected | util-linux: util-linux: nsenter --join-cgroup leaks root cgroup migration authority |
| libblkid1 | `2.41.5-0+deb13u1` | CVE-2026-78409 | affected | util-linux: util-linux: X-mount.subdir detached-tree resolution can escape via intermediate symlinks |
| libblkid1 | `2.41.5-0+deb13u1` | CVE-2026-78410 | affected | util-linux: util-linux: restricted bind mounts do not pin the source, allowing X-mount.owner/group/mode redire |
| liblastlog2-2 | `2.41.5-0+deb13u1` | CVE-2026-76642 | affected | util-linux: util-linux: failed external mount helper still runs privileged X-mount post-hooks |
| liblastlog2-2 | `2.41.5-0+deb13u1` | CVE-2026-78408 | affected | util-linux: util-linux: nsenter --join-cgroup leaks root cgroup migration authority |
| liblastlog2-2 | `2.41.5-0+deb13u1` | CVE-2026-78409 | affected | util-linux: util-linux: X-mount.subdir detached-tree resolution can escape via intermediate symlinks |
| liblastlog2-2 | `2.41.5-0+deb13u1` | CVE-2026-78410 | affected | util-linux: util-linux: restricted bind mounts do not pin the source, allowing X-mount.owner/group/mode redire |
| libmount1 | `2.41.5-0+deb13u1` | CVE-2026-76642 | affected | util-linux: util-linux: failed external mount helper still runs privileged X-mount post-hooks |
| libmount1 | `2.41.5-0+deb13u1` | CVE-2026-78408 | affected | util-linux: util-linux: nsenter --join-cgroup leaks root cgroup migration authority |
| libmount1 | `2.41.5-0+deb13u1` | CVE-2026-78409 | affected | util-linux: util-linux: X-mount.subdir detached-tree resolution can escape via intermediate symlinks |
| libmount1 | `2.41.5-0+deb13u1` | CVE-2026-78410 | affected | util-linux: util-linux: restricted bind mounts do not pin the source, allowing X-mount.owner/group/mode redire |
| libncursesw6 | `6.5+20250216-2` | CVE-2025-69720 | affected | ncurses: ncurses: Buffer overflow vulnerability may lead to arbitrary code execution. |
| libsmartcols1 | `2.41.5-0+deb13u1` | CVE-2026-76642 | affected | util-linux: util-linux: failed external mount helper still runs privileged X-mount post-hooks |
| libsmartcols1 | `2.41.5-0+deb13u1` | CVE-2026-78408 | affected | util-linux: util-linux: nsenter --join-cgroup leaks root cgroup migration authority |
| libsmartcols1 | `2.41.5-0+deb13u1` | CVE-2026-78409 | affected | util-linux: util-linux: X-mount.subdir detached-tree resolution can escape via intermediate symlinks |
| libsmartcols1 | `2.41.5-0+deb13u1` | CVE-2026-78410 | affected | util-linux: util-linux: restricted bind mounts do not pin the source, allowing X-mount.owner/group/mode redire |
| libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119373 | affected | sqlite: sqlite: Denial of service via heap-based buffer overflow in FTS5 |
| libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119374 | affected | sqlite: sqlite: Arbitrary code execution via corrupted FTS5 index |
| libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119379 | affected | sqlite: sqlite: Arbitrary code execution via crafted session changesets |
| libsystemd0 | `257.13-1~deb13u1` | CVE-2026-16742 | affected | systemd: systemd-homed: Local privilege escalation via missing home-record signature verification |
| libtinfo6 | `6.5+20250216-2` | CVE-2025-69720 | affected | ncurses: ncurses: Buffer overflow vulnerability may lead to arbitrary code execution. |
| libudev1 | `257.13-1~deb13u1` | CVE-2026-16742 | affected | systemd: systemd-homed: Local privilege escalation via missing home-record signature verification |
| libuuid1 | `2.41.5-0+deb13u1` | CVE-2026-76642 | affected | util-linux: util-linux: failed external mount helper still runs privileged X-mount post-hooks |
| libuuid1 | `2.41.5-0+deb13u1` | CVE-2026-78408 | affected | util-linux: util-linux: nsenter --join-cgroup leaks root cgroup migration authority |
| libuuid1 | `2.41.5-0+deb13u1` | CVE-2026-78409 | affected | util-linux: util-linux: X-mount.subdir detached-tree resolution can escape via intermediate symlinks |
| libuuid1 | `2.41.5-0+deb13u1` | CVE-2026-78410 | affected | util-linux: util-linux: restricted bind mounts do not pin the source, allowing X-mount.owner/group/mode redire |
| login | `1:4.16.0-2+really2.41.5-0+deb13u1` | CVE-2026-76642 | affected | util-linux: util-linux: failed external mount helper still runs privileged X-mount post-hooks |
| login | `1:4.16.0-2+really2.41.5-0+deb13u1` | CVE-2026-78408 | affected | util-linux: util-linux: nsenter --join-cgroup leaks root cgroup migration authority |
| login | `1:4.16.0-2+really2.41.5-0+deb13u1` | CVE-2026-78409 | affected | util-linux: util-linux: X-mount.subdir detached-tree resolution can escape via intermediate symlinks |
| login | `1:4.16.0-2+really2.41.5-0+deb13u1` | CVE-2026-78410 | affected | util-linux: util-linux: restricted bind mounts do not pin the source, allowing X-mount.owner/group/mode redire |
| mount | `2.41.5-0+deb13u1` | CVE-2026-76642 | affected | util-linux: util-linux: failed external mount helper still runs privileged X-mount post-hooks |
| mount | `2.41.5-0+deb13u1` | CVE-2026-78408 | affected | util-linux: util-linux: nsenter --join-cgroup leaks root cgroup migration authority |
| mount | `2.41.5-0+deb13u1` | CVE-2026-78409 | affected | util-linux: util-linux: X-mount.subdir detached-tree resolution can escape via intermediate symlinks |
| mount | `2.41.5-0+deb13u1` | CVE-2026-78410 | affected | util-linux: util-linux: restricted bind mounts do not pin the source, allowing X-mount.owner/group/mode redire |
| ncurses-base | `6.5+20250216-2` | CVE-2025-69720 | affected | ncurses: ncurses: Buffer overflow vulnerability may lead to arbitrary code execution. |
| ncurses-bin | `6.5+20250216-2` | CVE-2025-69720 | affected | ncurses: ncurses: Buffer overflow vulnerability may lead to arbitrary code execution. |
| perl-base | `5.40.1-6+deb13u1` | CVE-2026-9538 | fix_deferred | [debian fix_deferred] perl-Archive-Tar: perl-Archive-Tar: Denial of Service via crafted tar header with large  |
| util-linux | `2.41.5-0+deb13u1` | CVE-2026-76642 | affected | util-linux: util-linux: failed external mount helper still runs privileged X-mount post-hooks |
| util-linux | `2.41.5-0+deb13u1` | CVE-2026-78408 | affected | util-linux: util-linux: nsenter --join-cgroup leaks root cgroup migration authority |
| util-linux | `2.41.5-0+deb13u1` | CVE-2026-78409 | affected | util-linux: util-linux: X-mount.subdir detached-tree resolution can escape via intermediate symlinks |
| util-linux | `2.41.5-0+deb13u1` | CVE-2026-78410 | affected | util-linux: util-linux: restricted bind mounts do not pin the source, allowing X-mount.owner/group/mode redire |

## Full list (all severities)

| Severity | Package | Installed | Advisory | Fixed | Debian status |
|---|---|---|---|---|---|
| HIGH | bsdutils | `1:2.41.5-0+deb13u1` | CVE-2026-76642 | none | affected |
| HIGH | bsdutils | `1:2.41.5-0+deb13u1` | CVE-2026-78408 | none | affected |
| HIGH | bsdutils | `1:2.41.5-0+deb13u1` | CVE-2026-78409 | none | affected |
| HIGH | bsdutils | `1:2.41.5-0+deb13u1` | CVE-2026-78410 | none | affected |
| HIGH | libacl1 | `2.3.2-2+b1` | CVE-2026-54369 | none | affected |
| HIGH | libblkid1 | `2.41.5-0+deb13u1` | CVE-2026-76642 | none | affected |
| HIGH | libblkid1 | `2.41.5-0+deb13u1` | CVE-2026-78408 | none | affected |
| HIGH | libblkid1 | `2.41.5-0+deb13u1` | CVE-2026-78409 | none | affected |
| HIGH | libblkid1 | `2.41.5-0+deb13u1` | CVE-2026-78410 | none | affected |
| HIGH | liblastlog2-2 | `2.41.5-0+deb13u1` | CVE-2026-76642 | none | affected |
| HIGH | liblastlog2-2 | `2.41.5-0+deb13u1` | CVE-2026-78408 | none | affected |
| HIGH | liblastlog2-2 | `2.41.5-0+deb13u1` | CVE-2026-78409 | none | affected |
| HIGH | liblastlog2-2 | `2.41.5-0+deb13u1` | CVE-2026-78410 | none | affected |
| HIGH | libmount1 | `2.41.5-0+deb13u1` | CVE-2026-76642 | none | affected |
| HIGH | libmount1 | `2.41.5-0+deb13u1` | CVE-2026-78408 | none | affected |
| HIGH | libmount1 | `2.41.5-0+deb13u1` | CVE-2026-78409 | none | affected |
| HIGH | libmount1 | `2.41.5-0+deb13u1` | CVE-2026-78410 | none | affected |
| HIGH | libncursesw6 | `6.5+20250216-2` | CVE-2025-69720 | none | affected |
| HIGH | libsmartcols1 | `2.41.5-0+deb13u1` | CVE-2026-76642 | none | affected |
| HIGH | libsmartcols1 | `2.41.5-0+deb13u1` | CVE-2026-78408 | none | affected |
| HIGH | libsmartcols1 | `2.41.5-0+deb13u1` | CVE-2026-78409 | none | affected |
| HIGH | libsmartcols1 | `2.41.5-0+deb13u1` | CVE-2026-78410 | none | affected |
| HIGH | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119373 | none | affected |
| HIGH | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119374 | none | affected |
| HIGH | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119379 | none | affected |
| HIGH | libsystemd0 | `257.13-1~deb13u1` | CVE-2026-16742 | none | affected |
| HIGH | libtinfo6 | `6.5+20250216-2` | CVE-2025-69720 | none | affected |
| HIGH | libudev1 | `257.13-1~deb13u1` | CVE-2026-16742 | none | affected |
| HIGH | libuuid1 | `2.41.5-0+deb13u1` | CVE-2026-76642 | none | affected |
| HIGH | libuuid1 | `2.41.5-0+deb13u1` | CVE-2026-78408 | none | affected |
| HIGH | libuuid1 | `2.41.5-0+deb13u1` | CVE-2026-78409 | none | affected |
| HIGH | libuuid1 | `2.41.5-0+deb13u1` | CVE-2026-78410 | none | affected |
| HIGH | login | `1:4.16.0-2+really2.41.5-0+deb13u1` | CVE-2026-76642 | none | affected |
| HIGH | login | `1:4.16.0-2+really2.41.5-0+deb13u1` | CVE-2026-78408 | none | affected |
| HIGH | login | `1:4.16.0-2+really2.41.5-0+deb13u1` | CVE-2026-78409 | none | affected |
| HIGH | login | `1:4.16.0-2+really2.41.5-0+deb13u1` | CVE-2026-78410 | none | affected |
| HIGH | mount | `2.41.5-0+deb13u1` | CVE-2026-76642 | none | affected |
| HIGH | mount | `2.41.5-0+deb13u1` | CVE-2026-78408 | none | affected |
| HIGH | mount | `2.41.5-0+deb13u1` | CVE-2026-78409 | none | affected |
| HIGH | mount | `2.41.5-0+deb13u1` | CVE-2026-78410 | none | affected |
| HIGH | ncurses-base | `6.5+20250216-2` | CVE-2025-69720 | none | affected |
| HIGH | ncurses-bin | `6.5+20250216-2` | CVE-2025-69720 | none | affected |
| HIGH | perl-base | `5.40.1-6+deb13u1` | CVE-2026-9538 | none | fix_deferred |
| HIGH | util-linux | `2.41.5-0+deb13u1` | CVE-2026-76642 | none | affected |
| HIGH | util-linux | `2.41.5-0+deb13u1` | CVE-2026-78408 | none | affected |
| HIGH | util-linux | `2.41.5-0+deb13u1` | CVE-2026-78409 | none | affected |
| HIGH | util-linux | `2.41.5-0+deb13u1` | CVE-2026-78410 | none | affected |
| MEDIUM | bsdutils | `1:2.41.5-0+deb13u1` | CVE-2026-3184 | none | affected |
| MEDIUM | gcc-14-base | `14.2.0-19` | CVE-2026-102010 | none | affected |
| MEDIUM | gcc-14-base | `14.2.0-19` | CVE-2026-114690 | none | affected |
| MEDIUM | gcc-14-base | `14.2.0-19` | CVE-2026-114691 | none | affected |
| MEDIUM | gcc-14-base | `14.2.0-19` | CVE-2026-115455 | none | affected |
| MEDIUM | gcc-14-base | `14.2.0-19` | CVE-2026-95619 | none | affected |
| MEDIUM | libacl1 | `2.3.2-2+b1` | CVE-2026-54370 | none | affected |
| MEDIUM | libattr1 | `1:2.5.2-3` | CVE-2026-54371 | none | affected |
| MEDIUM | libblkid1 | `2.41.5-0+deb13u1` | CVE-2026-3184 | none | affected |
| MEDIUM | libbz2-1.0 | `1.0.8-6` | CVE-2026-42250 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-18374 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-19499 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-19542 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-5435 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-6238 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-6368 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-6791 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-77117 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-80489 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-84243 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-8674 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-86805 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-89092 | none | affected |
| MEDIUM | libc-bin | `2.41-12+deb13u4` | CVE-2026-95818 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-18374 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-19499 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-19542 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-5435 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-6238 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-6368 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-6791 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-77117 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-80489 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-84243 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-8674 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-86805 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-89092 | none | affected |
| MEDIUM | libc6 | `2.41-12+deb13u4` | CVE-2026-95818 | none | affected |
| MEDIUM | libgcc-s1 | `14.2.0-19` | CVE-2026-102010 | none | affected |
| MEDIUM | libgcc-s1 | `14.2.0-19` | CVE-2026-114690 | none | affected |
| MEDIUM | libgcc-s1 | `14.2.0-19` | CVE-2026-114691 | none | affected |
| MEDIUM | libgcc-s1 | `14.2.0-19` | CVE-2026-115455 | none | affected |
| MEDIUM | libgcc-s1 | `14.2.0-19` | CVE-2026-95619 | none | affected |
| MEDIUM | liblastlog2-2 | `2.41.5-0+deb13u1` | CVE-2026-3184 | none | affected |
| MEDIUM | libmount1 | `2.41.5-0+deb13u1` | CVE-2026-3184 | none | affected |
| MEDIUM | libpam-modules | `1.7.0-5` | CVE-2026-54411 | none | affected |
| MEDIUM | libpam-modules-bin | `1.7.0-5` | CVE-2026-54411 | none | affected |
| MEDIUM | libpam-runtime | `1.7.0-5` | CVE-2026-54411 | none | affected |
| MEDIUM | libpam0g | `1.7.0-5` | CVE-2026-54411 | none | affected |
| MEDIUM | libsmartcols1 | `2.41.5-0+deb13u1` | CVE-2026-3184 | none | affected |
| MEDIUM | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119371 | none | affected |
| MEDIUM | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119372 | none | affected |
| MEDIUM | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119375 | none | affected |
| MEDIUM | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119376 | none | affected |
| MEDIUM | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119378 | none | affected |
| MEDIUM | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119591 | none | affected |
| MEDIUM | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-50812 | none | affected |
| MEDIUM | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-50813 | none | affected |
| MEDIUM | libstdc++6 | `14.2.0-19` | CVE-2026-102010 | none | affected |
| MEDIUM | libstdc++6 | `14.2.0-19` | CVE-2026-114690 | none | affected |
| MEDIUM | libstdc++6 | `14.2.0-19` | CVE-2026-114691 | none | affected |
| MEDIUM | libstdc++6 | `14.2.0-19` | CVE-2026-115455 | none | affected |
| MEDIUM | libstdc++6 | `14.2.0-19` | CVE-2026-95619 | none | affected |
| MEDIUM | libsystemd0 | `257.13-1~deb13u1` | CVE-2026-15059 | none | affected |
| MEDIUM | libudev1 | `257.13-1~deb13u1` | CVE-2026-15059 | none | affected |
| MEDIUM | libuuid1 | `2.41.5-0+deb13u1` | CVE-2026-3184 | none | affected |
| MEDIUM | login | `1:4.16.0-2+really2.41.5-0+deb13u1` | CVE-2026-3184 | none | affected |
| MEDIUM | mount | `2.41.5-0+deb13u1` | CVE-2026-3184 | none | affected |
| MEDIUM | perl-base | `5.40.1-6+deb13u1` | CVE-2026-15534 | none | fix_deferred |
| MEDIUM | perl-base | `5.40.1-6+deb13u1` | CVE-2026-82560 | none | affected |
| MEDIUM | tar | `1.35+dfsg-3.1` | CVE-2026-18477 | none | affected |
| MEDIUM | tar | `1.35+dfsg-3.1` | CVE-2026-18508 | none | affected |
| MEDIUM | tar | `1.35+dfsg-3.1` | CVE-2026-5704 | none | affected |
| MEDIUM | util-linux | `2.41.5-0+deb13u1` | CVE-2026-3184 | none | affected |
| LOW | apt | `3.0.4` | CVE-2011-3374 | none | affected |
| LOW | bash | `5.2.37-2+b10` | TEMP-0841856-B18BAF | none | affected |
| LOW | bsdutils | `1:2.41.5-0+deb13u1` | CVE-2022-0563 | none | affected |
| LOW | coreutils | `9.7-3` | CVE-2017-18018 | none | affected |
| LOW | coreutils | `9.7-3` | CVE-2025-5278 | none | affected |
| LOW | coreutils | `9.7-3` | CVE-2026-56391 | none | affected |
| LOW | coreutils | `9.7-3` | CVE-2026-56392 | none | affected |
| LOW | dash | `0.5.12-12` | CVE-2026-102473 | none | affected |
| LOW | dash | `0.5.12-12` | CVE-2026-102474 | none | affected |
| LOW | diffutils | `1:3.10-4` | CVE-2026-53910 | none | affected |
| LOW | gcc-14-base | `14.2.0-19` | CVE-2026-115456 | none | affected |
| LOW | libapt-pkg7.0 | `3.0.4` | CVE-2011-3374 | none | affected |
| LOW | libblkid1 | `2.41.5-0+deb13u1` | CVE-2022-0563 | none | affected |
| LOW | libc-bin | `2.41-12+deb13u4` | CVE-2010-4756 | none | affected |
| LOW | libc-bin | `2.41-12+deb13u4` | CVE-2018-20796 | none | affected |
| LOW | libc-bin | `2.41-12+deb13u4` | CVE-2019-1010022 | none | affected |
| LOW | libc-bin | `2.41-12+deb13u4` | CVE-2019-1010023 | none | affected |
| LOW | libc-bin | `2.41-12+deb13u4` | CVE-2019-1010024 | none | affected |
| LOW | libc-bin | `2.41-12+deb13u4` | CVE-2019-1010025 | none | affected |
| LOW | libc-bin | `2.41-12+deb13u4` | CVE-2019-9192 | none | affected |
| LOW | libc-bin | `2.41-12+deb13u4` | CVE-2026-97399 | none | affected |
| LOW | libc6 | `2.41-12+deb13u4` | CVE-2010-4756 | none | affected |
| LOW | libc6 | `2.41-12+deb13u4` | CVE-2018-20796 | none | affected |
| LOW | libc6 | `2.41-12+deb13u4` | CVE-2019-1010022 | none | affected |
| LOW | libc6 | `2.41-12+deb13u4` | CVE-2019-1010023 | none | affected |
| LOW | libc6 | `2.41-12+deb13u4` | CVE-2019-1010024 | none | affected |
| LOW | libc6 | `2.41-12+deb13u4` | CVE-2019-1010025 | none | affected |
| LOW | libc6 | `2.41-12+deb13u4` | CVE-2019-9192 | none | affected |
| LOW | libc6 | `2.41-12+deb13u4` | CVE-2026-97399 | none | affected |
| LOW | libgcc-s1 | `14.2.0-19` | CVE-2026-115456 | none | affected |
| LOW | liblastlog2-2 | `2.41.5-0+deb13u1` | CVE-2022-0563 | none | affected |
| LOW | libmount1 | `2.41.5-0+deb13u1` | CVE-2022-0563 | none | affected |
| LOW | libncursesw6 | `6.5+20250216-2` | CVE-2025-6141 | none | affected |
| LOW | libsmartcols1 | `2.41.5-0+deb13u1` | CVE-2022-0563 | none | affected |
| LOW | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2021-45346 | none | affected |
| LOW | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2025-70873 | none | affected |
| LOW | libsqlite3-0 | `3.46.1-7+deb13u2` | CVE-2026-119377 | none | affected |
| LOW | libstdc++6 | `14.2.0-19` | CVE-2026-115456 | none | affected |
| LOW | libsystemd0 | `257.13-1~deb13u1` | CVE-2013-4392 | none | affected |
| LOW | libsystemd0 | `257.13-1~deb13u1` | CVE-2023-31437 | none | affected |
| LOW | libsystemd0 | `257.13-1~deb13u1` | CVE-2023-31438 | none | affected |
| LOW | libsystemd0 | `257.13-1~deb13u1` | CVE-2023-31439 | none | affected |
| LOW | libsystemd0 | `257.13-1~deb13u1` | CVE-2026-40228 | none | affected |
| LOW | libtinfo6 | `6.5+20250216-2` | CVE-2025-6141 | none | affected |
| LOW | libudev1 | `257.13-1~deb13u1` | CVE-2013-4392 | none | affected |
| LOW | libudev1 | `257.13-1~deb13u1` | CVE-2023-31437 | none | affected |
| LOW | libudev1 | `257.13-1~deb13u1` | CVE-2023-31438 | none | affected |
| LOW | libudev1 | `257.13-1~deb13u1` | CVE-2023-31439 | none | affected |
| LOW | libudev1 | `257.13-1~deb13u1` | CVE-2026-40228 | none | affected |
| LOW | libuuid1 | `2.41.5-0+deb13u1` | CVE-2022-0563 | none | affected |
| LOW | login | `1:4.16.0-2+really2.41.5-0+deb13u1` | CVE-2022-0563 | none | affected |
| LOW | login.defs | `1:4.17.4-2` | CVE-2007-5686 | none | affected |
| LOW | login.defs | `1:4.17.4-2` | CVE-2024-56433 | none | affected |
| LOW | login.defs | `1:4.17.4-2` | TEMP-0628843-DBAD28 | none | affected |
| LOW | mount | `2.41.5-0+deb13u1` | CVE-2022-0563 | none | affected |
| LOW | ncurses-base | `6.5+20250216-2` | CVE-2025-6141 | none | affected |
| LOW | ncurses-bin | `6.5+20250216-2` | CVE-2025-6141 | none | affected |
| LOW | passwd | `1:4.17.4-2` | CVE-2007-5686 | none | affected |
| LOW | passwd | `1:4.17.4-2` | CVE-2024-56433 | none | affected |
| LOW | passwd | `1:4.17.4-2` | TEMP-0628843-DBAD28 | none | affected |
| LOW | perl-base | `5.40.1-6+deb13u1` | CVE-2011-4116 | none | affected |
| LOW | sysvinit-utils | `3.14-4` | TEMP-0517018-A83CE6 | none | affected |
| LOW | tar | `1.35+dfsg-3.1` | CVE-2005-2541 | none | affected |
| LOW | tar | `1.35+dfsg-3.1` | TEMP-0290435-0B57B5 | none | affected |
| LOW | util-linux | `2.41.5-0+deb13u1` | CVE-2022-0563 | none | affected |
| UNKNOWN | libssl3t64 | `3.5.7-1~deb13u3` | CVE-2026-107496 | none | affected |
| UNKNOWN | libssl3t64 | `3.5.7-1~deb13u3` | CVE-2026-88822 | none | affected |
| UNKNOWN | libssl3t64 | `3.5.7-1~deb13u3` | CVE-2026-88823 | none | affected |
| UNKNOWN | libssl3t64 | `3.5.7-1~deb13u3` | CVE-2026-95691 | none | affected |
| UNKNOWN | libssl3t64 | `3.5.7-1~deb13u3` | CVE-2026-95692 | none | affected |
| UNKNOWN | openssl | `3.5.7-1~deb13u3` | CVE-2026-107496 | none | affected |
| UNKNOWN | openssl | `3.5.7-1~deb13u3` | CVE-2026-88822 | none | affected |
| UNKNOWN | openssl | `3.5.7-1~deb13u3` | CVE-2026-88823 | none | affected |
| UNKNOWN | openssl | `3.5.7-1~deb13u3` | CVE-2026-95691 | none | affected |
| UNKNOWN | openssl | `3.5.7-1~deb13u3` | CVE-2026-95692 | none | affected |
| UNKNOWN | openssl-provider-legacy | `3.5.7-1~deb13u3` | CVE-2026-107496 | none | affected |
| UNKNOWN | openssl-provider-legacy | `3.5.7-1~deb13u3` | CVE-2026-88822 | none | affected |
| UNKNOWN | openssl-provider-legacy | `3.5.7-1~deb13u3` | CVE-2026-88823 | none | affected |
| UNKNOWN | openssl-provider-legacy | `3.5.7-1~deb13u3` | CVE-2026-95691 | none | affected |
| UNKNOWN | openssl-provider-legacy | `3.5.7-1~deb13u3` | CVE-2026-95692 | none | affected |
