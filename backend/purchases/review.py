"""Submission, assignment and correction in the ordinary purchase workflow."""
import hashlib
import json

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.draft_inputs import MAX_DRAFT_LINES
from security.audit_chain import canonical_json_bytes
from security.authorization import has_live_unscoped_grant
from security.master_visibility import keeper_limited
from security.mfa_policy import is_active_gm_holder
from security.models import AuditAction
from security.services import record_audit_event

from .models import (
    EDITABLE_PURCHASE_STATUSES, Purchase, PurchaseDeliveryMode, PurchaseReviewAssignment, PurchaseReviewReturn,
    PurchaseStatus,
)
from .services import _commercial_snapshot, validate_purchase

VIEW_PERMISSION = "purchases.document.view"
SUBMIT_PERMISSION = "purchases.document.submit"
POST_PERMISSION = "purchases.document.post"
CANCEL_PERMISSION = "purchases.document.cancel"
SUBMIT_OPERATION = "purchases.document.review.submit"
ASSIGN_REVIEW_PERMISSION = "purchases.document.assign_review"
ASSIGN_REVIEW_OPERATION = "purchases.document.review.assign"
REVIEW_PERMISSION = "purchases.document.review"
RETURN_OPERATION = "purchases.document.review.return"


class PurchaseReviewConflict(RuntimeError):
    pass


class PurchaseReviewForbidden(RuntimeError):
    pass


def can_view_purchase(actor):
    return bool(getattr(actor, "is_authenticated", False) and not keeper_limited(actor)
                and has_live_unscoped_grant(actor, VIEW_PERMISSION))


def can_review_purchase(actor):
    return bool(getattr(actor, "is_authenticated", False) and not keeper_limited(actor)
                and has_live_unscoped_grant(actor, REVIEW_PERMISSION))


def current_purchase_review_assignment(purchase):
    return purchase.review_assignments.filter(version=purchase.submitted_version).select_related("reviewer").first()


def require_purchase_assignment(purchase, actor):
    if not can_review_purchase(actor):
        raise PurchaseReviewForbidden()
    assignment = current_purchase_review_assignment(purchase)
    if assignment is None or assignment.reviewer_id != actor.pk:
        raise PurchaseReviewForbidden()
    return assignment


def _review_snapshot(purchase):
    if (purchase.status not in EDITABLE_PURCHASE_STATUSES or purchase.delivery_mode != PurchaseDeliveryMode.IMMEDIATE
            or purchase.posted_at is not None or purchase.lines.filter(
                Q(transit_lot__isnull=False) | Q(landed_cost_allocations__isnull=False),
            ).exists()):
        return None
    limit = list(purchase.lines.values_list("id", flat=True)[:MAX_DRAFT_LINES + 1])
    if not 0 < len(limit) <= MAX_DRAFT_LINES:
        return None
    return _commercial_snapshot(purchase)


def _review_version(purchase, snapshot):
    payload = {"purchase_id": purchase.pk, "snapshot": snapshot}
    if purchase.status == PurchaseStatus.RETURNED:
        payload["previous_submission"] = purchase.submitted_version
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def purchase_review_version(purchase):
    snapshot = _review_snapshot(purchase)
    return _review_version(purchase, snapshot) if snapshot is not None else None


def _can_run_purchase_operation(actor, permission):
    return bool(
        actor and getattr(actor, "is_authenticated", False) and not keeper_limited(actor)
        and has_live_unscoped_grant(actor, "purchases.document.view")
        and has_live_unscoped_grant(actor, permission)
    )


def can_submit_purchase(actor):
    return _can_run_purchase_operation(actor, SUBMIT_PERMISSION)


def can_post_purchase(actor):
    return _can_run_purchase_operation(actor, POST_PERMISSION)


def can_cancel_purchase(actor):
    return _can_run_purchase_operation(actor, CANCEL_PERMISSION)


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
    previous_version = purchase.submitted_version
    if previous_version:
        snapshot["submitted_version"] = previous_version
    purchase.status = PurchaseStatus.SUBMITTED
    purchase.submitted_by = actor
    purchase.submitted_at = timezone.now()
    purchase.submitted_version = version
    purchase.save(update_fields=["status", "submitted_by", "submitted_at", "submitted_version"])
    record_audit_event(
        user=actor, action=AuditAction.UPDATE, entity="Purchase", entity_id=purchase.pk,
        reference=purchase.document_number, reason="Resubmitted for review" if previous_version else "Submitted for review",
        previous_state=snapshot,
        new_state={**snapshot, "status": purchase.status, "submitted_by_id": actor.pk,
                   "submitted_at": purchase.submitted_at, "submitted_version": version},
    )
    return purchase


@transaction.atomic
def assign_purchase_reviewer(purchase_id, *, version, previous_assignment_id, reviewer_username, reason, actor):
    if not is_active_gm_holder(actor) or not has_live_unscoped_grant(actor, ASSIGN_REVIEW_PERMISSION):
        raise PurchaseReviewForbidden()
    purchase = Purchase.objects.select_for_update().filter(pk=purchase_id).first()
    if purchase is None:
        raise PurchaseReviewForbidden()
    if purchase.status != PurchaseStatus.SUBMITTED or purchase.submitted_version != version:
        raise PurchaseReviewConflict("Reload the submitted purchase before assigning a reviewer.")
    previous = current_purchase_review_assignment(purchase)
    if previous_assignment_id != (previous.pk if previous else None):
        raise PurchaseReviewConflict("The reviewer changed. Reload the purchase before assigning it again.")
    reviewer = get_user_model().objects.filter(username=reviewer_username, is_active=True).first()
    if reviewer is None or not can_review_purchase(reviewer):
        raise ValueError("Choose an active account with permission to review purchases.")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        raise ValueError("Enter a reason of up to 500 characters.")
    if previous and previous.reviewer_id == reviewer.pk:
        return previous

    assignment = PurchaseReviewAssignment.objects.create(
        purchase=purchase, version=version, reviewer=reviewer, assigned_by=actor, reason=reason.strip(),
    )
    record_audit_event(
        user=actor, action=AuditAction.CREATE, entity="PurchaseReviewAssignment", entity_id=assignment.pk,
        reference=purchase.document_number, reason=assignment.reason,
        previous_state={"assignment_id": previous.pk, "reviewer_id": previous.reviewer_id} if previous else None,
        new_state={"purchase_id": purchase.pk, "submitted_version": version, "reviewer_id": reviewer.pk},
    )
    return assignment


@transaction.atomic
def return_purchase_for_correction(purchase_id, *, version, assignment_id, reason, actor):
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        raise ValueError("Enter a reason of up to 500 characters.")
    purchase = Purchase.objects.select_for_update().filter(pk=purchase_id, status=PurchaseStatus.SUBMITTED).first()
    if purchase is None:
        raise PurchaseReviewForbidden()
    assignment = require_purchase_assignment(purchase, actor)
    if purchase.submitted_version != version or assignment.pk != assignment_id:
        raise PurchaseReviewConflict("The review changed. Reload the assigned purchase before returning it.")
    returned = PurchaseReviewReturn.objects.create(
        assignment=assignment, submitted_by_id=purchase.submitted_by_id, submitted_at=purchase.submitted_at,
        reason=reason.strip(), submitted_snapshot=json.loads(canonical_json_bytes(_commercial_snapshot(purchase))),
    )
    if not Purchase.objects.all()._transition_review_version(
        pk=purchase.pk, version=version, expected_status=PurchaseStatus.SUBMITTED, new_status=PurchaseStatus.RETURNED,
    ):
        raise PurchaseReviewConflict("The review changed. Reload the assigned purchase before returning it.")
    before = {"status": purchase.status, "assignment_id": assignment.pk, "submitted_version": version}
    record_audit_event(
        user=actor, action=AuditAction.UPDATE, entity="Purchase", entity_id=purchase.pk,
        reference=purchase.document_number, reason=returned.reason, previous_state=before,
        new_state={**before, "status": PurchaseStatus.RETURNED, "review_return_id": returned.pk},
    )
    purchase.status = PurchaseStatus.RETURNED
    return purchase
