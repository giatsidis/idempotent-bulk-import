"""
Stand-in for the external notification service (e.g. welcome emails).

Set NOTIFY_FAIL=1 in the environment to simulate the service being down.
"""

import logging
import os

logger = logging.getLogger(__name__)


class NotificationError(Exception):
    pass


def notify(event_id, event_type, payload):
    """
    `event_id` is the outbox row id. A real service would use it to drop
    repeats, since delivery from the outbox is at-least-once.
    """
    if os.environ.get("NOTIFY_FAIL") == "1":
        raise NotificationError("notification service unavailable")
    logger.info("sent %s #%s: %s", event_type, event_id, payload)
