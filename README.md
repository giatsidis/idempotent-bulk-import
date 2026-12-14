# Idempotent bulk import (MIG-2318)

Bulk import endpoints for clients and patients that can be called again and
again without creating duplicates. Django + SQLite.

## Setup

Needs Python 3.12+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Start the service (http://127.0.0.1:8000):

```bash
python manage.py migrate && python manage.py runserver
```

Run the tests:

```bash
python manage.py test
```

The tests use a temporary `test_db.sqlite3` file rather than an in-memory
database, so the concurrency tests can share it between threads.

Welcome emails are sent by a separate command, which in production would run
from cron:

```bash
python manage.py send_notifications
```

The notification service is a stub that only logs. `NOTIFY_FAIL=1` makes it
fail, and `--retry-given-up` requeues notifications that hit the retry limit.

## API

```
POST /clinics/<clinic_id>/clients/bulk    source_id, first_name, last_name, email?
POST /clinics/<clinic_id>/patients/bulk   source_id, name, species, owner_source_id, date_of_birth? (YYYY-MM-DD)
```

The body is `{"records": [...]}`. The response has one result per record, in
the same order:

- `created` with the new `id`
- `existed` with the same `id` as the first time, plus `updated: true/false`
- `failed` with an `error`; the rest of the batch still goes through

Invalid JSON or a missing `records` list returns 400 and nothing is saved.
Otherwise the response is 200, even if some records failed.

```bash
curl -X POST http://127.0.0.1:8000/clinics/kettu-1/clients/bulk \
  -H 'Content-Type: application/json' \
  -d '{"records": [
        {"source_id": "c-1", "first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com"},
        {"source_id": "c-2", "first_name": "Bob"}
      ]}'

{"results": [
  {"source_id": "c-1", "status": "created", "id": 1},
  {"source_id": "c-2", "status": "failed", "error": "missing required fields: last_name"}
]}
```

## Why it's safe to retry

A record is identified by `(clinic_id, source_id)`, with a unique constraint on
that pair. I don't check whether a record exists before inserting, because two
parallel requests could both pass that check. Instead I try the insert. If the
constraint rejects it, I load the existing row and return its id as `existed`.

Each record is saved in its own transaction, so one bad record doesn't roll back
the others. SQLite runs in `IMMEDIATE` mode with a 20 s timeout, so parallel
writers wait for each other instead of failing with "database is locked".

The owner lookup for a patient only searches the same clinic.

## Changed data on resend

The latest version wins: the stored record is updated in place and keeps its
id. Optional fields that are left out get cleared.

The legacy system is the source of truth until go-live, and the delta runs
carry real corrections. Keeping the first version would silently drop those
corrections. Rejecting changes would force the migration team to delete and
resend records.

This approach has two weak spots:

- A late retry of an old batch can overwrite newer data. The fix is for the
  tool to send the legacy last-modified time, so the service can ignore older
  versions.
- After go-live, a rerun would overwrite edits made by clinic staff. Updates
  should be locked once a clinic is live.

## Welcome emails

When a client with an email is created, a row is written to an `Outbox` table in
the same transaction. So the email is queued if and only if the client was
saved. A unique constraint on (event, client) means reruns can't queue a second
email.

`send_notifications` sends pending rows:

- Failures stay queued and are retried on the next run.
- After 5 failed attempts a row is set aside. It isn't deleted, and
  `--retry-given-up` puts it back in the queue.
- Rows with the fewest attempts go first, so rows that keep failing don't block
  new ones.

Delivery is at-least-once. If the notification service accepts a send but its
response is lost, the email is sent again. The outbox id is passed along so the
service can drop duplicates. Only one sender should run at a time.

Two known gaps:

- The email address is copied when the row is queued, so a corrected address
  isn't used.
- A client created without an email never gets a welcome email, even if a later
  resend adds one.

## Tests

Everything is in `imports/tests.py`. Besides the basic create/retry cases, the
tests cover:

- updates on resend, clearing optional fields, and an invalid resend leaving
  the stored record untouched
- partial failures (missing fields, bad email, bad date, non-object records)
- a missing owner, an owner from another clinic, and moving a patient to a new
  owner
- welcome emails: queued once, retried, set aside after 5 failures, and not
  blocking new ones
- concurrency: 8 threads send the same batch at once, each with its own
  connection. Each record is created once and every thread gets the same id. A
  second test sends 8 different versions of one record in parallel and still
  ends up with one row.

## Assumptions

- The clinic is part of the URL, because legacy ids are only unique per clinic.
- `source_id` is compared as text, so `123` and `"123"` are the same record.
- Owners arrive in an earlier request than their patients (as the brief says).
- No auth, since this is a prototype.

## Out of scope

- Owners arriving after their patients: process clients first within a request.
  For later owners, either park the patient until the owner arrives, or have the
  tool retry `owner not found` results, which is already safe.
- Throttling: cap the batch size and the requests per clinic, and return 429
  with `Retry-After`. Retries are already safe, so the tool only has to wait.
- Progress over multi-day runs: the tool sends a run id with every batch. The
  service keeps created/existed/failed counts per run, exposes them, and lists
  the failed records.

## What I'd do next

- Add backoff between notification retries. Right now a five-minute outage
  uses up all 5 attempts. Alert when a row is set aside.
- Read the client's current email at send time.
- Reject wrong types (e.g. an object as `source_id`) and whitespace-only
  required fields. At the moment they get converted to text.
- Add concurrency tests for patients, and a test for the same `source_id`
  appearing twice in one batch.
- Ignore stale resends using the legacy last-modified time.
- Set a max batch size. Django rejects bodies over about 2.5 MB by default.
- Move to PostgreSQL. The `select_for_update` in the update path only matters
  there.

## How I used AI tools

I used an AI coding assistant throughout: to break the brief into steps, to
write the code and tests, and to review the result against the brief. I made
the design calls and reviewed each change, and I ran the tests after every one.

What I decided or corrected along the way:

- Changed data on resend: the assistant laid out the options and I chose
  "latest wins", because the deltas carry real corrections.
- I asked why it needed a particular Django version. The answer was SQLite's
  `IMMEDIATE` mode, which the concurrency handling depends on.
- I asked whether the code actually backed up the Part 2 answers, because they
  didn't make sense to me. It didn't:
  notifications were queued, but nothing sent them. That's why
  `send_notifications` exists.
- A review pass flagged that notifications which always fail would block newer
  ones. I added the retry limit and the ordering, with tests for both.
- The draft reply to the migration team claimed more than the code did. I
  corrected it, and I removed an unused email setting.

## Part 2

See [REPLY.md](REPLY.md).
