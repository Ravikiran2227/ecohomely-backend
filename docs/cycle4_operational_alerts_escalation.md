# Instant Cycle 4, workstream 7: operational alerts, acknowledgement and escalation

## 1. Built in Cycle 4 (flags off by default)

| Piece | Flag | Behaviour |
|---|---|---|
| Alert board | `INSTANT_ALERT_ACKS_ENABLED` | `GET /operations/alert-board` returns the Cycle 3 computed alerts plus a stable `key` (`{kind}:{job_id or reference_id or -}:{since ISO}`; for a scheduler task that never finished, the last part is `never`, because its `since` is only the read time), `acknowledged`, `acknowledgement {by, at, note}`, `escalated_at`, and `counts {high, medium, low, unacknowledged}`. The Cycle 3 `GET /operations/alerts` is unchanged. |
| Acknowledgement | same | `POST /operations/alert-board/acknowledgements {key, note?}`: 201 new; 200 already acknowledged (the first one stands, even under a race); 404 `alert_not_active` if the alert has cleared. Stored in append-only `alert_acknowledgements` (one per key). Acknowledging does not resolve anything: the alert stays until its cause clears. |
| Scheduler alerts | `INSTANT_SCHEDULER_ENABLED` | `scheduler_stale` (a task never ran, or has not finished within 3 × interval + 60 s; a never-run task has no age, so it is shown and can be acknowledged but is not escalated by age; the escalation task itself needs the scheduler running) and `scheduler_failing` (≥ 3 consecutive failures), both high. |
| Escalation (mock only) | `INSTANT_ALERT_ESCALATION_ENABLED` | The scheduler task `alert_escalation` (`python -m app.scheduler run --tasks alert_escalation`). A **high** alert that is unacknowledged for `INSTANT_ALERT_ESCALATION_AFTER_MINUTES` is sent once per key to each `INSTANT_ALERT_ONCALL_RECIPIENTS` entry through an `AlertNotifier`, and recorded in append-only `alert_escalations` (outcome `simulated`/`sent`/`failed`). Only `MockAlertNotifier` exists: **nothing reaches a person.** |

Fail-closed configuration: enabling escalation without both the delay and the recipients is a startup error, and
`APP_ENV=production` refuses the escalation flag outright until a real channel exists and the Owner approves it.

## 2. Out-of-hours notification: prepared, not active

The `AlertNotifier` protocol (`send(recipient, subject, body) -> bool`, plus a `name`) is the single seam for a real
channel. Candidates, each needing credentials and an Owner decision:

| Channel | Needs | Notes |
|---|---|---|
| SMS (existing OTP SMS vendor, if any) | API key, DLT-registered template (India) | Reaches phones without an app. |
| Email (transactional provider) | API key, verified sender domain | Cheap; slower to notice at night. |
| Push to an Ops app/device | FCM credentials (as workstream 1) + an Ops device registry | Needs an Ops mobile client (none exists). |
| Phone call / paging service | Paging-provider account | Strongest wake-up guarantee. |

Engineering then adds one class implementing `AlertNotifier`, with a provider-off unit test and a production
gate, and nothing else changes.

## 3. Escalation design (proposed, for Owner approval)

1. **Level 1** (built): high and unacknowledged for N minutes → on-call list, once per alert key.
2. **Level 2** (not built): still unacknowledged after M more minutes → a second list (manager). This needs a `level`
   column on `alert_escalations` (UNIQUE `(alert_key, level)`) in a later migration.
3. **Business hours** (not built): during hours, the board only; out of hours, escalate. This needs an Owner-defined
   timezone (IST assumed, not decided), hours and holiday calendar.
4. **Medium alerts** (not built): a digest every X hours, not paging.

## 4. Owner decisions required

1. The on-call recipients (people/roles) and the channel (from §2).
2. The escalation delay N (minutes) for high alerts. There is no default by design.
3. Whether level 2 and medium-alert digests are wanted, and their M and X.
4. Business hours, timezone and holidays (or "always escalate").
5. Who may acknowledge (today any Operations actor), and whether a note is mandatory.
6. Alert thresholds now hard-coded from Cycle 3 (30 min stale dispatch / validation, 15 min extra work, 24 h
   applications, 3 scheduler failures): confirm or change them.
