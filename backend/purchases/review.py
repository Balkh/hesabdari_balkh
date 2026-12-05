"""Submission of ordinary purchases into the commercial review workflow."""
import hashlib

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.draft_inputs import MAX_DRAFT_LINES
from security.audit_chain import canonical_json_bytes
from security.authorization import has_live_unscoped_grant
from security.master_visibility import keeper_limited
from security.models import AuditAction
from security.services import record_audit_event

from .models import Purchase, PurchaseDeliveryMode, PurchaseStatus
from .services import _snapshot, validate_purchase

SUBMIT_PERMISSION = "purchases.document.submit"
SUBMIT_OPERATION = "purchases.document.review.submit"


class PurchaseReviewConflict(RuntimeError):
    pass


class PurchaseReviewForbidden(RuntimeError):
    pass


def _review_snapshot(purchase):
    if (purchase.status != PurchaseStatus.DRAFT or purchase.delivery_mode != PurchaseDeliveryMode.IMMEDIATE
            or purchase.posted_at is not None or purchase.lines.filter(
                Q(transit_lot__isnull=False) | Q(landed_cost_allocations__isnull=False),
            ).exists()):
        return None
    limit = list(purchase.lines.values_list("id", flat=True)[:MAX_DRAFT_LINES + 1])
    if not 0 < len(limit) <= MAX_DRAFT_LINES:
        return None
    return {**_snapshot(purchase), "description": purchase.description,
            "exchange_rate": str(purchase.exchange_rate), "rate_date": purchase.rate_date.isoformat()}


def _review_version(purchase, snapshot):
    return hashlib.sha256(canonical_json_bytes({"purchase_id": purchase.pk, "snapshot": snapshot})).hexdigest()


def purchase_review_version(purchase):
    snapshot = _review_snapshot(purchase)
    return _review_version(purchase, snapshot) if snapshot is not None else None


def can_submit_purchase(actor):
    return bool(
        actor and getattr(actor, "is_authenticated", False) and not keeper_limited(actor)
        and has_live_unscoped_grant(actor, "purchases.document.view")
        and has_live_unscoped_grant(actor, SUBMIT_PERMISSION)
    )


@transaction.atomic
def submit_purchase_for_review(purchase_id, *, version, actor):
    if not can_submit_purchase(actor):
        raise PurchaseReviewForbidden("Purchase submission requires separate view and submission permissions.")
    purchase = Purchase.objects.select_for_update().get(pk=purchase_id)
    if purchase.status == PurchaseStatus.SUBMITTED and purchase.submitted_version == version:
        return purchase
    snapshot = _review_snapshot(purchase)
    if snapshot is None:
        raise PurchaseReviewConflict("Only a complete ordinary purchase draft can enter review.")
    if version != _review_version(purchase, snapshot):
        raise PurchaseReviewConflict("The purchase draft changed. Reload it before submitting for review.")
    validate_purchase(purchase)
    purchase.status = PurchaseStatus.SUBMITTED
    purchase.submitted_by = actor
    purchase.submitted_at = timezone.now()
    purchase.submitted_version = version
    purchase.save(update_fields=["status", "submitted_by", "submitted_at", "submitted_version"])
    record_audit_event(
        user=actor, action=AuditAction.UPDATE, entity="Purchase", entity_id=purchase.pk,
        reference=purchase.document_number, reason="Submitted for review", previous_state=snapshot,
        new_state={**snapshot, "status": purchase.status, "submitted_by_id": actor.pk,
                   "submitted_at": purchase.submitted_at, "submitted_version": version},
    )
    return purchase
