"""Commercial approval and revocation of an exact ordinary purchase version."""
import json

from django.db import transaction

from core.draft_inputs import INVOICE_MATCHED
from security.audit_chain import canonical_json_bytes
from security.authorization import has_live_unscoped_grant
from security.mfa_policy import is_active_gm_holder
from security.models import AuditAction
from security.services import record_audit_event

from .evidence import verified_purchase_invoice
from .models import Purchase, PurchaseApprovalRevocation, PurchaseCancellation, PurchaseCommercialApproval, PurchaseStatus
from .review import PurchaseReviewConflict, PurchaseReviewForbidden, can_cancel_purchase
from .services import _commercial_snapshot


APPROVAL_PERMISSION = "purchases.document.approve"
APPROVE_OPERATION = "purchases.document.commercial.approve"
REVOKE_APPROVAL_OPERATION = "purchases.document.commercial.revoke_approval"
CANCEL_OPERATION = "purchases.document.commercial.cancel"


def active_purchase_approval(purchase):
    return purchase.commercial_approvals.filter(version=purchase.submitted_version, revocation__isnull=True).select_related(
        "approved_by",
    ).defer("submitted_snapshot").first()


def approved_purchase_terms(purchase):
    snapshot = {
        **_commercial_snapshot(purchase), "status": PurchaseStatus.SUBMITTED, "submitted_by_id": purchase.submitted_by_id,
        "submitted_at": purchase.submitted_at, "submitted_version": purchase.submitted_version,
    }
    return json.loads(canonical_json_bytes(snapshot))


def _locked_version(purchase_id, *, version, expected_status):
    purchase = Purchase.objects.select_for_update().filter(pk=purchase_id).first()
    if purchase is None:
        raise PurchaseReviewForbidden()
    if purchase.status != expected_status or purchase.submitted_version != version:
        raise PurchaseReviewConflict("The purchase version or approval status changed. Reload the document.")
    return purchase


def _set_status(purchase, new_status):
    if not Purchase.objects.all()._transition_review_version(
        pk=purchase.pk, version=purchase.submitted_version, expected_status=purchase.status, new_status=new_status,
    ):
        raise PurchaseReviewConflict("The purchase version or approval status changed. Reload the document.")
    purchase.status = new_status


@transaction.atomic
def approve_purchase_version(purchase_id, *, version, invoice_id, invoice_check, actor):
    if not is_active_gm_holder(actor) or not has_live_unscoped_grant(actor, APPROVAL_PERMISSION):
        raise PurchaseReviewForbidden()
    purchase = _locked_version(purchase_id, version=version, expected_status=PurchaseStatus.SUBMITTED)
    if invoice_check != INVOICE_MATCHED:
        raise ValueError("Confirm that the supplier invoice matches the submitted purchase.")
    invoice = verified_purchase_invoice(purchase, invoice_id)
    approval = PurchaseCommercialApproval.objects.create(
        purchase=purchase, version=version, invoice=invoice, approved_by=actor,
        submitted_snapshot=approved_purchase_terms(purchase),
    )
    _set_status(purchase, PurchaseStatus.APPROVED)
    record_audit_event(
        user=actor, action=AuditAction.APPROVE, entity="PurchaseCommercialApproval", entity_id=approval.pk,
        reference=purchase.document_number, reason="General Manager confirmed the invoice matches the submitted purchase",
        previous_state={"status": PurchaseStatus.SUBMITTED, "version": version},
        new_state={"status": purchase.status, "purchase_id": purchase.pk, "version": version,
                   "invoice_id": invoice.pk, "invoice_sha256": invoice.sha256, "invoice_check": invoice_check},
    )
    return purchase


@transaction.atomic
def revoke_purchase_approval(purchase_id, *, version, approval_id, reason, actor):
    if not is_active_gm_holder(actor) or not has_live_unscoped_grant(actor, APPROVAL_PERMISSION):
        raise PurchaseReviewForbidden()
    purchase = _locked_version(purchase_id, version=version, expected_status=PurchaseStatus.APPROVED)
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        raise ValueError("Enter a revocation reason of up to 500 characters.")
    approval = active_purchase_approval(purchase)
    if approval is None or approval.pk != approval_id:
        raise PurchaseReviewConflict("The commercial approval changed. Reload the purchase.")
    revocation = PurchaseApprovalRevocation.objects.create(approval=approval, revoked_by=actor, reason=reason.strip())
    _set_status(purchase, PurchaseStatus.RETURNED)
    record_audit_event(
        user=actor, action=AuditAction.UPDATE, entity="PurchaseCommercialApproval", entity_id=approval.pk,
        reference=purchase.document_number, reason=revocation.reason,
        previous_state={"status": PurchaseStatus.APPROVED, "version": version},
        new_state={"status": purchase.status, "purchase_id": purchase.pk, "version": version, "revocation_id": revocation.pk},
    )
    return purchase


@transaction.atomic
def cancel_approved_purchase(purchase_id, *, version, approval_id, reason, actor):
    if not can_cancel_purchase(actor):
        raise PurchaseReviewForbidden()
    purchase = _locked_version(purchase_id, version=version, expected_status=PurchaseStatus.APPROVED)
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        raise ValueError("Enter a cancellation reason of up to 500 characters.")
    approval = active_purchase_approval(purchase)
    if approval is None or approval.pk != approval_id:
        raise PurchaseReviewConflict("The commercial approval changed. Reload the purchase.")

    cancellation = PurchaseCancellation.objects.create(approval=approval, cancelled_by=actor, reason=reason.strip())
    _set_status(purchase, PurchaseStatus.CANCELLED)
    record_audit_event(
        user=actor, action=AuditAction.UPDATE, entity="PurchaseCancellation", entity_id=cancellation.pk,
        reference=purchase.document_number, reason=cancellation.reason,
        previous_state={"status": PurchaseStatus.APPROVED, "version": version},
        new_state={"status": purchase.status, "purchase_id": purchase.pk, "version": version,
                   "approval_id": approval.pk, "invoice_id": approval.invoice_id},
    )
    return purchase
