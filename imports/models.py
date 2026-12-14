from django.db import models
from django.db.models import Q


class Client(models.Model):
    """A pet owner, identified by the source system's ID within a clinic."""

    clinic_id = models.CharField(max_length=64)
    source_id = models.CharField(max_length=128)
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    email = models.EmailField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["clinic_id", "source_id"],
                name="uniq_client_clinic_source",
            ),
        ]

    def __str__(self):
        return f"{self.first_name} {self.last_name} ({self.clinic_id}/{self.source_id})"


class Patient(models.Model):
    """An animal, identified by the source system's ID within a clinic."""

    clinic_id = models.CharField(max_length=64)
    source_id = models.CharField(max_length=128)
    name = models.CharField(max_length=150)
    species = models.CharField(max_length=64)
    date_of_birth = models.DateField(null=True, blank=True)
    owner = models.ForeignKey(
        Client,
        on_delete=models.PROTECT,
        related_name="patients",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["clinic_id", "source_id"],
                name="uniq_patient_clinic_source",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.clinic_id}/{self.source_id})"


class Outbox(models.Model):
    """
    Transactional outbox for side effects (e.g. welcome emails).

    Rows are written in the same transaction as the import, so a notification
    exists if and only if the data it refers to was committed. The unique
    constraint on (event_type, client) makes enqueueing idempotent: re-running
    an import cannot queue a second welcome email for the same client.
    """

    class EventType(models.TextChoices):
        WELCOME_EMAIL = "welcome_email", "Welcome email"

    event_type = models.CharField(max_length=64, choices=EventType.choices)
    client = models.ForeignKey(
        Client,
        on_delete=models.CASCADE,
        related_name="outbox_events",
    )
    payload = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["event_type", "client"],
                name="uniq_outbox_event_per_client",
            ),
        ]
        indexes = [
            # Fast lookup of pending work for the dispatcher.
            models.Index(
                fields=["created_at"],
                name="outbox_pending_idx",
                condition=Q(sent_at__isnull=True),
            ),
        ]

    def __str__(self):
        status = "sent" if self.sent_at else "pending"
        return f"{self.event_type} → client {self.client_id} ({status})"
