# Security policy — ECOHOMELY Backend

> **Placeholder:** `<SECURITY_CONTACT>` below must be replaced with the
> Owner's real security contact before the repository is published
> (M9c.3.4 activation checklist, `docs/m9c3_4_repository_governance.md`). No
> contact address has been chosen yet; do not guess one.

## Supported scope

This policy covers the ECOHOMELY Backend API in this repository:

- the FastAPI application (`app/`), its database migrations (`alembic/`), the
  container image (`Dockerfile`), deployment scripts (`deploy/`), and its CI
  and security tooling;
- the `main` branch and the image currently deployed from it.

The platform is pre-release. Older images, forks and local modifications are
not supported. Issues in the client apps belong to their own repositories'
security policies; issues in Microsoft Azure, Google Firebase or other
third-party services should be reported to that provider.

## Reporting a vulnerability

Report privately — **never** in a public issue, pull request, discussion or
commit message:

1. Use GitHub's **private vulnerability reporting** ("Security" tab →
   "Report a vulnerability") once it is enabled for this repository, or
2. contact `<SECURITY_CONTACT>`.

Please include:

- the affected endpoint or component, and the version or image digest if
  known;
- the steps to reproduce, and the impact you observed;
- any proof of concept, kept to the minimum needed to show the issue.

Do not include real users' personal data. If credentials, tokens or keys are
involved, describe where they are — do not send the values.

## Responsible disclosure

- We acknowledge the report, investigate it, and keep you informed of the
  outcome and the planned fix.
- Test only against your own accounts and data. Do not access, modify or
  delete other people's data, run denial-of-service or load tests, use social
  engineering, or go beyond what is needed to demonstrate the issue.
- Good-faith research that follows this policy will not be treated as abuse.

## No public disclosure of unpatched vulnerabilities

Do not disclose a vulnerability publicly — or share details beyond the Owner —
until a fix has been deployed and the Owner has agreed a disclosure date.
The same applies to maintainers: an unpatched vulnerability is discussed only
in a private advisory, never in public issues, pull requests or commit
messages.
