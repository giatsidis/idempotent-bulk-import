from django.core.management.base import BaseCommand

from imports import outbox


class Command(BaseCommand):
    help = "Send pending outbox notifications (e.g. welcome emails). Failed ones stay pending."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument(
            "--retry-given-up", action="store_true",
            help="First put notifications that used up their attempts back in the queue.",
        )

    def handle(self, *args, limit, retry_given_up, **options):
        if retry_given_up:
            self.stdout.write(f"requeued={outbox.retry_given_up()}")
        sent, failed = outbox.send_pending(limit=limit)
        self.stdout.write(
            f"sent={sent} failed={failed} still_pending={outbox.retryable().count()} "
            f"gave_up={outbox.given_up().count()}"
        )
