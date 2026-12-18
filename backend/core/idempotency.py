import hashlib
from contextlib import contextmanager
from django.db import IntegrityError, transaction
from .models import IdempotencyRecord


class DuplicateOperationError(RuntimeError):
    pass


def bounded_reference(value, *, limit=128):
    """Keep existing identifiers stable and digest only oversized derived references."""
    if len(value) <= limit:
        return value
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


@contextmanager
def idempotent_operation(*, key: str, operation: str):
    """Reserve a critical operation key for the duration of one atomic operation."""
    if not key or len(key) > 128:
        raise ValueError("A valid idempotency key is required")
    try:
        with transaction.atomic():
            record = IdempotencyRecord.objects.create(key=key, operation=operation)
            yield record
    except IntegrityError as exc:
        raise DuplicateOperationError("This operation has already been submitted") from exc
