# Reminders: backend and deployment

K. reminds users before each task: 15 minutes before by default, set per
task (or per recurring series) from 0 minutes ("when it starts") to one
week, or turned off. Reminders reach the native iOS app over APNs and
browsers or Home Screen web apps over Web Push. The client side (service
worker, Capacitor, Xcode) is in `frontend/NOTIFICATIONS.md`.

## How it works

```
task / series / occurrence change ─ commit ─▶ service.notifications.sync_after_commit
                                               (reconcile_user: what should be queued)
                                                        │
                                       notification_deliveries (the queue)
                                                        │
                    jobs.notification_worker ◀──────────┘  (separate process)
                      recover stuck rows → claim due rows (FOR UPDATE SKIP LOCKED)
                      → recheck the task → send to every active push_devices row
                          ├─ ios → APNs (HTTP/2, .p8 token auth)
                          └─ web → Web Push (VAPID)
```

- **One scheduler for every platform.** `service.notifications` decides
  which reminders exist and when; APNs and Web Push only deliver.
- **Deterministic and idempotent.** `reconcile_user` computes the reminders
  a user should get over the next 14 days (one-off tasks and recurring
  occurrences, each with its own offset, and all-day tasks, once on their
  first day at their own `reminder_time`, 09:00 by default, in the user's
  zone; key `allday:<id>`) and brings the queue in line:
  missing ones are queued, pending ones that no longer apply are
  cancelled. `(reminder_key, scheduled_at)` is unique, so nothing is queued
  twice. It runs after every committed change from the task API, the
  planner's writer, recurring edits and Google Calendar sync, and the worker
  re-runs it for every user with a device every 10 minutes (which also
  queues the next weeks of recurring occurrences).
- **The agents never touch the queue.** They may set `reminder_enabled` /
  `reminder_minutes_before` on tasks they propose; the models validate the
  range (0–10080) and the database checks it again.
- **Stale reminders are never sent.** A reminder whose time has passed is
  not queued, and the worker checks the task again right before sending
  (moved, completed, deleted, reminders turned off, or started more than 5
  minutes ago → cancelled).
- **Delivery:** `sent` means a push service accepted it for at least one of
  the user's devices; whether the device displayed it can't be known.
  Transient failures retry with exponential backoff (30 s doubling, at most
  30 min, at most 5 attempts, never past the task's start + 5 min), and only
  to the devices that failed. Invalid tokens and expired subscriptions are
  deactivated. Rows a crashed worker left `processing` for 5 minutes go back
  to the queue. Delivery is at least once: a crash between a push service
  accepting and the worker recording it can repeat a reminder, and the
  collapse id (APNs) / topic (Web Push) make the repeat replace the first.
- **Sign out everywhere** (`/user/auth/logout-all`) also deactivates every
  device; a device re-registers when it signs in again.

## Database migration

`migrations/0006_notifications.sql` adds:

- `task.reminder_enabled` (default true), `task.reminder_minutes_before`
  (default 15) — existing tasks get the defaults; same on `recurring_task`;
- `push_devices` — one row per installation (`platform` ios/web,
  `installation_id`, APNs token or Web Push endpoint, Web Push keys, APNs
  environment, `is_active`);
- `notification_deliveries` — the queue.

RLS is enabled with no policies on both new tables, like every other table:
only the backend's database role reads them. The web service applies
migrations on startup (`data.init_db`), so **deploy the web service before
starting the worker**. To apply by hand: `PYTHONPATH=src .backend/bin/python -m data.migrate`.

## Environment variables (Render)

Set on **both** the web service and the worker. Never commit them.

| Variable | Value |
|---|---|
| `APNS_KEY_ID` | The 10-character Key ID of the APNs key |
| `APNS_TEAM_ID` | Your Apple Developer Team ID (`P89QB4UG96` per the Xcode project) |
| `APNS_BUNDLE_ID` | `com.kenneth.k` |
| `APNS_PRIVATE_KEY` | The full contents of the `.p8` file. Multi-line values work; so does one line with `\n` |
| `APNS_ENVIRONMENT` | `production` (default for a device whose build doesn't say; a token from a debug build is retried on the sandbox automatically) |
| `VAPID_PUBLIC_KEY` | base64url public key (given to browsers by `GET /notifications/config`) |
| `VAPID_PRIVATE_KEY` | base64url private key (backend only) |
| `VAPID_SUBJECT` | `mailto:you@yourdomain` or an https URL — push services contact it about problems |

With a provider's variables unset, the app still runs; that provider's
devices just aren't sent to (`GET /notifications/config` reports which are on).

### APNs key (.p8)

1. developer.apple.com → Certificates, Identifiers & Profiles → **Keys** → +.
2. Name it, tick **Apple Push Notifications service (APNs)**, choose
   Sandbox & Production, Continue, Register.
3. **Download** the `.p8` (only once) and note the **Key ID**. Team ID is
   under Membership.
4. Paste the file contents into `APNS_PRIVATE_KEY` on Render; keep the file
   in a password manager, not the repo.

### VAPID keys

Generate once (changing them later invalidates every browser subscription;
browsers re-subscribe the next time the user opens K.):

```bash
cd backend && .backend/bin/python - <<'PY'
import base64
from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
v = Vapid(); v.generate_keys()
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
print("VAPID_PUBLIC_KEY=" + b64(v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)))
print("VAPID_PRIVATE_KEY=" + b64(v.private_key.private_numbers().private_value.to_bytes(32, "big")))
PY
```

## The worker on Render

Create a **Background Worker** from the `k-backend` repository (Render
background workers need a paid instance type):

- **Runtime:** Docker (the same `Dockerfile` as the web service)
- **Docker Command:** `python -m jobs.notification_worker`
- **Environment:** the same variables as the web service (`DATABASE_URL`,
  `SECRET_KEY`, … plus the APNs/VAPID ones above). An environment group
  shared by both services keeps them in step.
- **Instances:** one is enough. More are safe (rows are claimed with
  `FOR UPDATE SKIP LOCKED`) but unnecessary.

On deploys Render sends SIGTERM; the worker finishes its current pass and
exits, and anything left `processing` is recovered by the next worker after
5 minutes. Locally: `cd backend/src && ../.backend/bin/python -m jobs.notification_worker`.

## API

- `GET /notifications/config` → `{vapid_public_key, web_push, apns}` (public)
- `POST /notifications/devices/register` (signed in) — `{platform: "ios",
  installation_id, token, apns_environment?}` or `{platform: "web",
  installation_id, subscription: {endpoint, keys: {p256dh, auth}}}`. The
  installation keeps one row (a new token or subscription replaces it); a
  token can belong to one installation; moving an installation to another
  account needs the token already on file (409 otherwise).
- `DELETE /notifications/devices/{id}` (signed in, own devices only) → 204
- Task, recurring and calendar responses carry `reminder_enabled` and
  `reminder_minutes_before`; `POST /task` and `PATCH /task/{id}` (and
  `PATCH /recurring/{id}`) accept them.

## Tests

`src/test/unit/service/test_notifications.py` (preferences and scheduling,
every mutation path, recurring, Google sync, DST),
`src/test/unit/jobs/test_notification_worker.py` (claiming, concurrent
workers, retries, invalid tokens, crash recovery, idempotency),
`src/test/unit/service/test_push_providers.py` (APNs against a mock HTTP
transport with a real ES256 JWT; Web Push through real pywebpush encryption
and VAPID signing, decrypted in the test), and
`src/test/full/test_notifications_api.py` (registration, ownership, task API
fields, end to end). No Apple or browser credentials are needed.
