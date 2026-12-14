"""
Idempotent bulk import endpoints.

Each record is saved in its own transaction. Two requests sending the same
(clinic_id, source_id) cannot both create it: the database's unique
constraint stops the second insert, and the record is reported as "existed".
One bad record never rolls back the rest of the batch.
"""

import json

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import Client, Outbox, Patient

CLIENT_REQUIRED = ("source_id", "first_name", "last_name")
PATIENT_REQUIRED = ("source_id", "name", "species", "owner_source_id")

# Fields a resend may change. A resent record replaces the stored one in full.
CLIENT_FIELDS = ("first_name", "last_name", "email")
PATIENT_FIELDS = ("name", "species", "date_of_birth", "owner_id")


# --- request / result helpers ------------------------------------------------

def _parse_records(request):
    try:
        body = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return None, "body must be valid JSON"
    if not isinstance(body, dict) or not isinstance(body.get("records"), list):
        return None, 'body must be an object with a "records" list'
    return body["records"], None


def _failed(source_id, error):
    return {"source_id": source_id, "status": "failed", "error": error}


def _missing(record, required):
    return [f for f in required if record.get(f) in (None, "")]


def _validation_message(exc):
    if hasattr(exc, "message_dict"):
        return "; ".join(
            f"{field}: {' '.join(msgs)}" for field, msgs in exc.message_dict.items()
        )
    return " ".join(exc.messages)


def _create_or_update(model, instance, fields, on_create=None):
    """
    Insert `instance` in its own transaction. If the unique constraint on
    (clinic_id, source_id) rejects it, update the row that is already there
    with any of `fields` that differ.
    """
    source_id = instance.source_id
    try:
        # Validates max lengths, email format, date format, etc. Uniqueness is
        # left to the database, which is the only race-free place to check it.
        instance.full_clean(validate_unique=False, validate_constraints=False)
    except ValidationError as exc:
        return _failed(source_id, _validation_message(exc))

    try:
        with transaction.atomic():
            instance.save(force_insert=True)
            if on_create is not None:
                on_create(instance)
        return {"source_id": source_id, "status": "created", "id": instance.pk}
    except IntegrityError:
        # The atomic block has rolled back, so the connection is usable again.
        pass

    with transaction.atomic():
        # A no-op on SQLite (IMMEDIATE already serializes writers); on
        # PostgreSQL it locks the row so concurrent updates cannot interleave.
        existing = (
            model.objects.select_for_update()
            .filter(clinic_id=instance.clinic_id, source_id=source_id)
            .first()
        )
        if existing is None:
            # Some other constraint failed; this is not a duplicate.
            return _failed(source_id, "could not save record")
        # full_clean() normalized the incoming values, so this compares like
        # with like (e.g. a date, not "2020-05-01").
        changed = [f for f in fields if getattr(existing, f) != getattr(instance, f)]
        if changed:
            for f in changed:
                setattr(existing, f, getattr(instance, f))
            existing.save(update_fields=[*changed, "updated_at"])

    return {"source_id": source_id, "status": "existed", "id": existing.pk,
            "updated": bool(changed)}


# --- per-record handlers -----------------------------------------------------

def _enqueue_welcome_email(client):
    # Same transaction as the client insert: the email is queued if and only if
    # the client was created by this request.
    if client.email:
        Outbox.objects.create(
            event_type=Outbox.EventType.WELCOME_EMAIL,
            client=client,
            payload={"email": client.email, "first_name": client.first_name},
        )


def _import_client(clinic_id, record):
    if not isinstance(record, dict):
        return _failed(None, "record must be an object")
    source_id = record.get("source_id")
    missing = _missing(record, CLIENT_REQUIRED)
    if missing:
        return _failed(source_id, f"missing required fields: {', '.join(missing)}")

    client = Client(
        clinic_id=clinic_id,
        source_id=source_id,
        first_name=record["first_name"],
        last_name=record["last_name"],
        email=record.get("email") or "",
    )
    return _create_or_update(Client, client, CLIENT_FIELDS,
                             on_create=_enqueue_welcome_email)


def _import_patient(clinic_id, record):
    if not isinstance(record, dict):
        return _failed(None, "record must be an object")
    source_id = record.get("source_id")
    missing = _missing(record, PATIENT_REQUIRED)
    if missing:
        return _failed(source_id, f"missing required fields: {', '.join(missing)}")

    owner_source_id = record["owner_source_id"]
    # Scoped to this clinic: a patient can never be attached to another
    # clinic's client.
    owner = Client.objects.filter(
        clinic_id=clinic_id, source_id=str(owner_source_id)
    ).first()
    if owner is None:
        return _failed(source_id, f"owner {owner_source_id} not found")

    patient = Patient(
        clinic_id=clinic_id,
        source_id=source_id,
        name=record["name"],
        species=record["species"],
        date_of_birth=record.get("date_of_birth") or None,
        owner=owner,
    )
    return _create_or_update(Patient, patient, PATIENT_FIELDS)


# --- views -------------------------------------------------------------------

def _bulk(request, clinic_id, import_one):
    records, error = _parse_records(request)
    if error:
        return JsonResponse({"error": error}, status=400)
    return JsonResponse({"results": [import_one(clinic_id, r) for r in records]})


@csrf_exempt
@require_POST
def bulk_clients(request, clinic_id):
    return _bulk(request, clinic_id, _import_client)


@csrf_exempt
@require_POST
def bulk_patients(request, clinic_id):
    return _bulk(request, clinic_id, _import_patient)
