"""
Sends pending outbox rows. Safe to run as often as you like: a row that was
sent is never picked up again, and a row that failed stays pending for the
next run.

A row that has failed MAX_ATTEMPTS times is no longer retried. It stays in the
table, unsent, with its last error, so it can be inspected and put back in the
queue with retry_given_up() once the cause is fixed. Nothing is deleted.
Without this limit, rows that can never be sent would sit at the front of the
queue forever and keep newer rows from being sent.

Rows with the fewest attempts go first, so a new notification is never stuck
behind older ones that keep failing.

Run a single dispatcher at a time. Two in parallel could both send the same
row; on PostgreSQL, select_for_update(skip_locked=True) would let several
run side by side.
"""

from django.db.models import F
from django.utils import timezone

from .models import Outbox
from .notifications import notify

MAX_ATTEMPTS = 5


def retryable():
    """Rows that are unsent and have not used up their attempts."""
    return Outbox.objects.filter(sent_at__isnull=True, attempts__lt=MAX_ATTEMPTS)


def given_up():
    """Rows that are unsent and will not be retried automatically."""
    return Outbox.objects.filter(sent_at__isnull=True, attempts__gte=MAX_ATTEMPTS)


def retry_given_up():
    """Put rows that used up their attempts back in the queue."""
    return given_up().update(attempts=0)


def send_pending(limit=100):
    sent = failed = 0
    pending = retryable().order_by("attempts", "created_at")[:limit]
    for event in pending:
        try:
            notify(event.pk, event.event_type, event.payload)
        except Exception as exc:
            Outbox.objects.filter(pk=event.pk).update(
                attempts=F("attempts") + 1, last_error=str(exc)
            )
            failed += 1
        else:
            Outbox.objects.filter(pk=event.pk).update(
                attempts=F("attempts") + 1, last_error="", sent_at=timezone.now()
            )
            sent += 1
    return sent, failed
