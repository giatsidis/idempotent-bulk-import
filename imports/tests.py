import json
import threading
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test import Client as HttpClient
from django.test import TestCase, TransactionTestCase

from .models import Client, Outbox, Patient
from .notifications import NotificationError
from .outbox import MAX_ATTEMPTS, send_pending


def post(http, url, records):
    return http.post(url, data=json.dumps({"records": records}),
                     content_type="application/json")


CLIENTS_URL = "/clinics/clinic-1/clients/bulk"
PATIENTS_URL = "/clinics/clinic-1/patients/bulk"


class ClientBulkTests(TestCase):
    def test_creates_then_reports_existed_on_retry(self):
        records = [{"source_id": "c-1", "first_name": "Ada", "last_name": "Lovelace",
                    "email": "ada@example.com"}]

        first = post(self.client, CLIENTS_URL, records).json()["results"]
        second = post(self.client, CLIENTS_URL, records).json()["results"]

        self.assertEqual(first[0]["status"], "created")
        self.assertEqual(second, [{"source_id": "c-1", "status": "existed",
                                   "id": first[0]["id"], "updated": False}])
        self.assertEqual(Client.objects.count(), 1)

    def test_resend_with_changed_data_updates_in_place(self):
        rec = {"source_id": "c-1", "first_name": "Ada", "last_name": "Lovelace",
               "email": "ada@example.com"}
        first = post(self.client, CLIENTS_URL, [rec]).json()["results"][0]
        second = post(self.client, CLIENTS_URL,
                      [{**rec, "last_name": "King"}]).json()["results"][0]

        self.assertEqual(second, {"source_id": "c-1", "status": "existed",
                                  "id": first["id"], "updated": True})
        self.assertEqual(Client.objects.get().last_name, "King")
        self.assertEqual(Outbox.objects.count(), 1)  # no second welcome email

    def test_resend_without_optional_field_clears_it(self):
        rec = {"source_id": "c-1", "first_name": "Ada", "last_name": "L",
               "email": "ada@example.com"}
        post(self.client, CLIENTS_URL, [rec])
        del rec["email"]
        result = post(self.client, CLIENTS_URL, [rec]).json()["results"][0]

        self.assertTrue(result["updated"])
        self.assertEqual(Client.objects.get().email, "")

    def test_invalid_resend_does_not_touch_stored_record(self):
        rec = {"source_id": "c-1", "first_name": "Ada", "last_name": "L",
               "email": "ada@example.com"}
        post(self.client, CLIENTS_URL, [rec])
        result = post(self.client, CLIENTS_URL,
                      [{**rec, "email": "nope"}]).json()["results"][0]

        self.assertEqual(result["status"], "failed")
        self.assertEqual(Client.objects.get().email, "ada@example.com")

    def test_bad_record_does_not_sink_the_batch(self):
        results = post(self.client, CLIENTS_URL, [
            {"source_id": "c-1", "first_name": "Ada", "last_name": "Lovelace"},
            {"source_id": "c-2", "first_name": "Bob"},
            {"source_id": "c-3", "first_name": "Cy", "last_name": "X", "email": "nope"},
            "not an object",
            {"source_id": "c-4", "first_name": "Di", "last_name": "Y"},
        ]).json()["results"]

        self.assertEqual([r["status"] for r in results],
                         ["created", "failed", "failed", "failed", "created"])
        self.assertEqual(results[1]["error"], "missing required fields: last_name")
        self.assertIn("email", results[2]["error"])
        self.assertEqual(Client.objects.count(), 2)

    def test_same_source_id_in_other_clinic_is_a_different_client(self):
        rec = [{"source_id": "c-1", "first_name": "Ada", "last_name": "L"}]
        a = post(self.client, CLIENTS_URL, rec).json()["results"][0]
        b = post(self.client, "/clinics/clinic-2/clients/bulk", rec).json()["results"][0]
        self.assertEqual((a["status"], b["status"]), ("created", "created"))
        self.assertNotEqual(a["id"], b["id"])

    def test_welcome_email_queued_once_and_only_with_email(self):
        records = [
            {"source_id": "c-1", "first_name": "Ada", "last_name": "L",
             "email": "ada@example.com"},
            {"source_id": "c-2", "first_name": "Bob", "last_name": "M"},
        ]
        post(self.client, CLIENTS_URL, records)
        post(self.client, CLIENTS_URL, records)

        self.assertEqual(Outbox.objects.count(), 1)
        self.assertEqual(Outbox.objects.get().client.source_id, "c-1")

    def test_rejects_malformed_body(self):
        self.assertEqual(self.client.post(CLIENTS_URL, data="{",
                                          content_type="application/json").status_code, 400)
        self.assertEqual(self.client.post(CLIENTS_URL, data=json.dumps({"records": {}}),
                                          content_type="application/json").status_code, 400)
        self.assertEqual(self.client.get(CLIENTS_URL).status_code, 405)


class PatientBulkTests(TestCase):
    def setUp(self):
        self.owner = Client.objects.create(clinic_id="clinic-1", source_id="c-1",
                                           first_name="Ada", last_name="L")

    def test_creates_then_existed(self):
        rec = [{"source_id": "p-1", "name": "Rex", "species": "dog",
                "owner_source_id": "c-1", "date_of_birth": "2020-05-01"}]
        first = post(self.client, PATIENTS_URL, rec).json()["results"][0]
        second = post(self.client, PATIENTS_URL, rec).json()["results"][0]

        self.assertEqual(first["status"], "created")
        self.assertEqual(second, {"source_id": "p-1", "status": "existed",
                                  "id": first["id"], "updated": False})
        self.assertEqual(Patient.objects.get().owner, self.owner)

    def test_resend_with_new_owner_moves_patient(self):
        new_owner = Client.objects.create(clinic_id="clinic-1", source_id="c-2",
                                          first_name="Bob", last_name="M")
        rec = {"source_id": "p-1", "name": "Rex", "species": "dog",
               "owner_source_id": "c-1"}
        post(self.client, PATIENTS_URL, [rec])
        result = post(self.client, PATIENTS_URL,
                      [{**rec, "owner_source_id": "c-2"}]).json()["results"][0]

        self.assertTrue(result["updated"])
        self.assertEqual(Patient.objects.get().owner, new_owner)

    def test_owner_not_found(self):
        result = post(self.client, PATIENTS_URL, [
            {"source_id": "p-9", "name": "Rex", "species": "dog", "owner_source_id": "c-99"},
        ]).json()["results"][0]
        self.assertEqual(result, {"source_id": "p-9", "status": "failed",
                                  "error": "owner c-99 not found"})

    def test_owner_from_another_clinic_is_not_found(self):
        result = post(self.client, "/clinics/clinic-2/patients/bulk", [
            {"source_id": "p-1", "name": "Rex", "species": "dog", "owner_source_id": "c-1"},
        ]).json()["results"][0]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(Patient.objects.count(), 0)

    def test_invalid_date_fails_only_that_record(self):
        results = post(self.client, PATIENTS_URL, [
            {"source_id": "p-1", "name": "Rex", "species": "dog",
             "owner_source_id": "c-1", "date_of_birth": "not-a-date"},
            {"source_id": "p-2", "name": "Tom", "species": "cat", "owner_source_id": "c-1"},
        ]).json()["results"]
        self.assertEqual([r["status"] for r in results], ["failed", "created"])
        self.assertIn("date_of_birth", results[0]["error"])


class NotificationTests(TestCase):
    def setUp(self):
        post(self.client, CLIENTS_URL, [{"source_id": "c-1", "first_name": "Ada",
                                         "last_name": "L", "email": "ada@example.com"}])

    def test_failed_send_stays_pending_and_is_retried(self):
        with patch("imports.outbox.notify", side_effect=NotificationError("down")):
            self.assertEqual(send_pending(), (0, 1))
        event = Outbox.objects.get()
        self.assertIsNone(event.sent_at)
        self.assertEqual((event.attempts, event.last_error), (1, "down"))

        with patch("imports.outbox.notify") as notify:
            self.assertEqual(send_pending(), (1, 0))
        notify.assert_called_once_with(event.pk, "welcome_email",
                                       {"email": "ada@example.com", "first_name": "Ada"})
        event.refresh_from_db()
        self.assertIsNotNone(event.sent_at)
        self.assertEqual((event.attempts, event.last_error), (2, ""))

    def test_sent_notification_is_not_sent_again(self):
        with patch("imports.outbox.notify") as notify:
            send_pending()
            send_pending()
        self.assertEqual(notify.call_count, 1)

    def test_rerunning_the_import_after_a_failed_send_queues_nothing_new(self):
        with patch("imports.outbox.notify", side_effect=NotificationError("down")):
            send_pending()
        result = post(self.client, CLIENTS_URL, [{"source_id": "c-1", "first_name": "Ada",
                                                  "last_name": "L",
                                                  "email": "ada@example.com"}])
        self.assertEqual(result.json()["results"][0]["status"], "existed")
        self.assertEqual(Outbox.objects.count(), 1)

        with patch("imports.outbox.notify") as notify:
            send_pending()
        self.assertEqual(notify.call_count, 1)

    def test_command_reports_counts(self):
        out = StringIO()
        with patch("imports.outbox.notify", side_effect=NotificationError("down")):
            call_command("send_notifications", stdout=out)
        self.assertEqual(out.getvalue().strip(),
                         "sent=0 failed=1 still_pending=1 gave_up=0")

    def test_gives_up_after_max_attempts(self):
        with patch("imports.outbox.notify", side_effect=NotificationError("down")):
            for _ in range(MAX_ATTEMPTS):
                send_pending()
            # Used up its attempts: not tried again.
            self.assertEqual(send_pending(), (0, 0))

        event = Outbox.objects.get()
        self.assertIsNone(event.sent_at)  # Kept, unsent, for someone to inspect.
        self.assertEqual((event.attempts, event.last_error), (MAX_ATTEMPTS, "down"))

        out = StringIO()
        call_command("send_notifications", stdout=out)
        self.assertEqual(out.getvalue().strip(),
                         "sent=0 failed=0 still_pending=0 gave_up=1")

        # Once the cause is fixed, it can be put back in the queue and sent.
        out = StringIO()
        with patch("imports.outbox.notify") as notify:
            call_command("send_notifications", "--retry-given-up", stdout=out)
        notify.assert_called_once()
        self.assertEqual(out.getvalue().split(),
                         ["requeued=1", "sent=1", "failed=0", "still_pending=0", "gave_up=0"])
        event.refresh_from_db()
        self.assertIsNotNone(event.sent_at)

    def test_failing_rows_do_not_block_new_ones(self):
        # A batch of old rows that keep failing fills the whole run...
        post(self.client, CLIENTS_URL, [
            {"source_id": f"old-{i}", "first_name": "O", "last_name": "L",
             "email": f"old{i}@example.com"} for i in range(3)])
        with patch("imports.outbox.notify", side_effect=NotificationError("down")):
            send_pending()

        # ...then a new client arrives. With room for only 3 rows per run,
        # the new row must still be sent before the old ones are retried.
        post(self.client, CLIENTS_URL, [{"source_id": "new", "first_name": "N",
                                         "last_name": "L", "email": "new@example.com"}])
        with patch("imports.outbox.notify") as notify:
            send_pending(limit=3)
        sent_to = [c.args[2]["email"] for c in notify.call_args_list]
        self.assertEqual(sent_to[0], "new@example.com")


class ConcurrentImportTests(TransactionTestCase):
    """Real threads, real transactions, one shared SQLite file."""

    THREADS = 8

    def _run_in_parallel(self, url, records_for_thread):
        barrier = threading.Barrier(self.THREADS)
        responses, errors = [], []

        def worker(records):
            try:
                barrier.wait()  # Start every request at the same moment.
                responses.append(post(HttpClient(), url, records).json()["results"])
            except Exception as exc:  # Surface in the main thread.
                errors.append(exc)
            finally:
                connection.close()  # Each thread has its own DB connection.

        threads = [threading.Thread(target=worker, args=(records_for_thread(i),))
                   for i in range(self.THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(responses), self.THREADS)
        return responses

    def test_same_batch_sent_in_parallel_creates_each_record_once(self):
        records = [{"source_id": f"c-{i}", "first_name": "F", "last_name": "L",
                    "email": f"c{i}@example.com"} for i in range(5)]

        responses = self._run_in_parallel(CLIENTS_URL, lambda _: records)

        self.assertEqual(Client.objects.count(), 5)
        self.assertEqual(Outbox.objects.count(), 5)
        for i in range(5):
            per_record = [r[i] for r in responses]
            statuses = sorted(r["status"] for r in per_record)
            self.assertEqual(statuses, ["created"] + ["existed"] * (self.THREADS - 1))
            # Every response points at the same row.
            self.assertEqual(len({r["id"] for r in per_record}), 1)
            # Identical data: nobody rewrote the row.
            self.assertFalse(any(r.get("updated") for r in per_record))

    def test_different_versions_in_parallel_still_one_row(self):
        def version(i):
            return [{"source_id": "c-1", "first_name": "F", "last_name": f"v{i}"}]

        responses = self._run_in_parallel(CLIENTS_URL, version)

        self.assertEqual(Client.objects.count(), 1)
        results = [r[0] for r in responses]
        self.assertEqual(len({r["id"] for r in results}), 1)
        self.assertEqual(sum(r["status"] == "created" for r in results), 1)
        # Last write wins: the stored row is one of the versions that was sent.
        self.assertIn(Client.objects.get().last_name,
                      {f"v{i}" for i in range(self.THREADS)})
