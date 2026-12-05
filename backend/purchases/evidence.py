"""Supplier invoice files linked to an exact submitted purchase version."""
import hashlib
import logging

from django.db import transaction
from django.db.models import Value

from core.evidence_files import MAX_EVIDENCE_FILES, EvidenceFileInvalid, read_evidence_upload
from security.models import AuditAction
from security.services import record_audit_event

from .models import Purchase, PurchaseInvoice, PurchaseStatus
from .review import PurchaseReviewConflict, PurchaseReviewForbidden, can_submit_purchase


PENDING_EVIDENCE = "PENDING_EVIDENCE"
INVOICE_ATTACHED = "INVOICE_ATTACHED"
logger = logging.getLogger("core.requests")


class PurchaseInvoiceUnavailable(RuntimeError):
    pass


def _invoices(purchase):
    return purchase.invoices.filter(version=purchase.submitted_version)


def purchase_evidence(purchase, *, can_access_files):
    invoices = _invoices(purchase)
    if can_access_files:
        files = list(invoices.order_by("-id").annotate(kind=Value("INVOICE")).values(
            "id", "kind", "filename", "size_bytes", "uploaded_at",
        ))
        has_invoice = bool(files)
    else:
        files = []
        has_invoice = invoices.exists()
    return {"version": purchase.submitted_version,
            "state": INVOICE_ATTACHED if has_invoice else PENDING_EVIDENCE, "files": files}


@transaction.atomic
def attach_purchase_invoice(purchase_id, *, version, upload, actor):
    if not can_submit_purchase(actor):
        raise PurchaseReviewForbidden()
    purchase = Purchase.objects.select_for_update().filter(pk=purchase_id).first()
    if purchase is None:
        raise PurchaseReviewForbidden()
    if purchase.status != PurchaseStatus.SUBMITTED or purchase.submitted_version != version:
        raise PurchaseReviewConflict("Reload the submitted purchase before attaching an invoice.")
    filename, content = read_evidence_upload(upload)
    digest = hashlib.sha256(content).hexdigest()
    invoices = _invoices(purchase)
    existing = invoices.filter(sha256=digest).values_list("pk", flat=True).first()
    if existing is not None:
        return existing
    if invoices.count() >= MAX_EVIDENCE_FILES:
        raise EvidenceFileInvalid("This version already has the maximum number of invoice files.")
    item = PurchaseInvoice.objects.create(
        purchase=purchase, version=version, filename=filename, size_bytes=len(content), sha256=digest,
        uploaded_by=actor, content=content,
    )
    record_audit_event(
        user=actor, action=AuditAction.CREATE, entity="PurchaseInvoice", entity_id=item.pk,
        reference=purchase.document_number, reason="Supplier invoice attached to submitted purchase version",
        new_state={"purchase_id": purchase.pk, "version": version, "size_bytes": item.size_bytes, "sha256": digest},
    )
    return item.pk


@transaction.atomic
def read_purchase_invoice(purchase_id, invoice_id, *, actor, download):
    if not can_submit_purchase(actor):
        raise PurchaseReviewForbidden()
    purchase = Purchase.objects.select_for_update().filter(pk=purchase_id, status=PurchaseStatus.SUBMITTED).first()
    if purchase is None:
        raise PurchaseReviewForbidden()
    fields = ["id", "version", "filename", "size_bytes", "sha256"]
    if download:
        fields.append("content")
    item = _invoices(purchase).only(*fields).filter(pk=invoice_id).first()
    if item is None:
        raise PurchaseReviewForbidden()
    if not download:
        return item, b""
    content = bytes(item.content)
    if len(content) != item.size_bytes or hashlib.sha256(content).hexdigest() != item.sha256:
        logger.error("Purchase invoice integrity check failed purchase_id=%s invoice_id=%s", purchase_id, invoice_id)
        raise PurchaseInvoiceUnavailable()
    record_audit_event(
        user=actor, action=AuditAction.ACCESS_GRANTED, entity="PurchaseInvoice", entity_id=item.pk,
        reference=purchase.document_number, reason="Purchase invoice download authorized",
        new_state={"purchase_id": purchase_id, "version": item.version, "sha256": item.sha256},
    )
    return item, content
