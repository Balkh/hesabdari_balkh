"""Commercial approval and revocation for an exact submitted sale version."""
import json

from django.db import transaction

from core.draft_inputs import INVOICE_MATCHED
from security.audit_chain import canonical_json_bytes
from security.authorization import has_live_unscoped_grant
from security.mfa_policy import is_active_gm_holder
from security.models import AuditAction
from security.services import record_audit_event

from .evidence import verified_sale_invoice
from .models import Sale, SaleApprovalRevocation, SaleCommercialApproval, SaleStatus
from .services import SaleReviewConflict, SaleReviewForbidden, SalesValidationError, _sale_audit_snapshot

APPROVAL_PERMISSION = "sales.document.approve"
APPROVE_OPERATION = "sales.document.commercial.approve"
REVOKE_APPROVAL_OPERATION = "sales.document.commercial.revoke_approval"


def _locked_version(sale_id, *, version, expected_status, actor):
    sale = Sale.objects.select_for_update().filter(pk=sale_id).first()
    if sale is None or not is_active_gm_holder(actor) or not has_live_unscoped_grant(actor, APPROVAL_PERMISSION):
        raise SaleReviewForbidden("Only the active General Manager may act on commercial approval.")
    if sale.status != expected_status or sale.submitted_version != version:
        raise SaleReviewConflict("The sale version or approval status changed. Reload the document.")
    return sale


def _set_status(sale, status):
    if not Sale.objects.all()._transition_review_version(
        pk=sale.pk, version=sale.submitted_version, expected_status=sale.status, new_status=status,
    ):
        raise SaleReviewConflict("The sale version or approval status changed. Reload the document.")
    sale.status = status


def approved_terms(sale):
    snapshot = {
        **_sale_audit_snapshot(sale), "status": SaleStatus.SUBMITTED,
        "submitted_by_id": sale.submitted_by_id, "submitted_at": sale.submitted_at,
        "submitted_version": sale.submitted_version,
    }
    return json.loads(canonical_json_bytes(snapshot))


@transaction.atomic
def approve_sale_version(sale_id, *, version, invoice_id, invoice_check, actor):
    sale = _locked_version(sale_id, version=version, expected_status=SaleStatus.SUBMITTED, actor=actor)
    if invoice_check != INVOICE_MATCHED:
        raise SalesValidationError("Confirm that the selected invoice matches the submitted sale.")
    invoice = verified_sale_invoice(sale, invoice_id)
    approval = SaleCommercialApproval.objects.create(
        sale=sale, version=version, invoice=invoice, approved_by=actor,
        submitted_snapshot=approved_terms(sale),
    )
    _set_status(sale, SaleStatus.APPROVED)
    record_audit_event(
        user=actor, action=AuditAction.APPROVE, entity="SaleCommercialApproval", entity_id=approval.pk,
        reference=sale.document_number, reason="General Manager confirmed the invoice matches the commercial sale",
        previous_state={"status": SaleStatus.SUBMITTED, "version": version},
        new_state={"status": sale.status, "sale_id": sale.pk, "version": version,
                   "invoice_id": invoice.pk, "invoice_sha256": invoice.sha256, "invoice_check": invoice_check},
    )
    return sale


@transaction.atomic
def revoke_sale_approval(sale_id, *, version, approval_id, reason, actor):
    sale = _locked_version(sale_id, version=version, expected_status=SaleStatus.APPROVED, actor=actor)
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        raise SalesValidationError("Enter a revocation reason of up to 500 characters.")
    reason = reason.strip()
    approval = sale.commercial_approvals.filter(pk=approval_id, version=version).only("id").first()
    if approval is None:
        raise SaleReviewConflict("The commercial approval changed. Reload the document.")
    revocation = SaleApprovalRevocation.objects.create(approval=approval, revoked_by=actor, reason=reason)
    _set_status(sale, SaleStatus.RETURNED)
    record_audit_event(
        user=actor, action=AuditAction.UPDATE, entity="SaleCommercialApproval", entity_id=approval.pk,
        reference=sale.document_number, reason=reason,
        previous_state={"status": SaleStatus.APPROVED, "version": version},
        new_state={"status": sale.status, "sale_id": sale.pk, "version": version, "revocation_id": revocation.pk},
    )
    return sale
