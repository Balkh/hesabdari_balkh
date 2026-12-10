"""Supplier invoices and optional warehouse receipts for a submitted purchase version."""
import hashlib
import logging

from django.db import transaction
from django.db.models import Q

from core.evidence_files import MAX_EVIDENCE_FILES, EvidenceFileInvalid, read_evidence_upload
from security.models import AuditAction
from security.services import record_audit_event

from .models import Purchase, PurchaseApprovalRevocation, PurchaseEvidence, PurchaseEvidenceKind, PurchaseReviewReturn, PurchaseStatus
from .review import (
    PurchaseReviewConflict, PurchaseReviewForbidden, can_cancel_purchase, can_post_purchase,
    can_submit_purchase, require_purchase_assignment,
)


PENDING_EVIDENCE = "PENDING_EVIDENCE"
INVOICE_ATTACHED = "INVOICE_ATTACHED"
REQUIRED_PURCHASE_EVIDENCE = PurchaseEvidenceKind.INVOICE
AUDIT_ENTITIES = {
    PurchaseEvidenceKind.INVOICE: "PurchaseInvoice",
    PurchaseEvidenceKind.WAREHOUSE_RECEIPT: "PurchaseWarehouseReceipt",
}
logger = logging.getLogger("core.requests")


class PurchaseEvidenceUnavailable(RuntimeError):
    pass


def _verified_evidence_bytes(item):
    content = bytes(item.content)
    if len(content) != item.size_bytes or hashlib.sha256(content).hexdigest() != item.sha256:
        logger.error("Purchase evidence integrity check failed purchase_id=%s evidence_id=%s", item.purchase_id, item.pk)
        raise PurchaseEvidenceUnavailable()
    return content


def verified_purchase_invoice(purchase, invoice_id):
    invoice = _evidence_files(purchase).filter(pk=invoice_id, kind=REQUIRED_PURCHASE_EVIDENCE).first()
    if invoice is None:
        raise ValueError("Select a supplier invoice attached to this exact purchase version.")
    _verified_evidence_bytes(invoice)
    return invoice


def _evidence_files(purchase):
    return purchase.evidence_files.filter(version=purchase.submitted_version)


def purchase_evidence(purchase, *, can_access_files, version=None):
    version = purchase.submitted_version if version is None else version
    attached = purchase.evidence_files.filter(version=version)
    if can_access_files:
        files = list(attached.order_by("-id").values(
            "id", "kind", "filename", "size_bytes", "uploaded_at",
        ))
        has_invoice = any(item["kind"] == REQUIRED_PURCHASE_EVIDENCE for item in files)
    else:
        files = []
        has_invoice = attached.filter(kind=REQUIRED_PURCHASE_EVIDENCE).exists()
    return {"version": version,
            "state": INVOICE_ATTACHED if has_invoice else PENDING_EVIDENCE, "files": files}


@transaction.atomic
def attach_purchase_evidence(purchase_id, *, version, kind, upload, actor):
    if not can_submit_purchase(actor):
        raise PurchaseReviewForbidden()
    purchase = Purchase.objects.select_for_update().filter(pk=purchase_id).first()
    if purchase is None:
        raise PurchaseReviewForbidden()
    if purchase.status != PurchaseStatus.SUBMITTED or purchase.submitted_version != version:
        raise PurchaseReviewConflict("Reload the submitted purchase before attaching evidence.")
    try:
        kind = PurchaseEvidenceKind(kind)
    except ValueError as exc:
        raise EvidenceFileInvalid("Choose a supported purchase evidence category.") from exc
    filename, content = read_evidence_upload(upload)
    digest = hashlib.sha256(content).hexdigest()
    attached = _evidence_files(purchase)
    existing = attached.filter(kind=kind, sha256=digest).values_list("pk", flat=True).first()
    if existing is not None:
        return existing
    count = attached.count()
    if count >= MAX_EVIDENCE_FILES or (
        count == MAX_EVIDENCE_FILES - 1 and kind != REQUIRED_PURCHASE_EVIDENCE
        and not attached.filter(kind=REQUIRED_PURCHASE_EVIDENCE).exists()
    ):
        raise EvidenceFileInvalid("This version already has the maximum number of evidence files for this category.")
    item = PurchaseEvidence.objects.create(
        purchase=purchase, version=version, kind=kind, filename=filename, size_bytes=len(content), sha256=digest,
        uploaded_by=actor, content=content,
    )
    record_audit_event(
        user=actor, action=AuditAction.CREATE, entity=AUDIT_ENTITIES[kind], entity_id=item.pk,
        reference=purchase.document_number, reason=f"{kind.label} attached to submitted purchase version",
        new_state={"purchase_id": purchase.pk, "version": version, "size_bytes": item.size_bytes, "sha256": digest},
    )
    return item.pk


@transaction.atomic
def read_purchase_evidence(purchase_id, evidence_id, *, kind, actor, download, assigned_only=False):
    can_read_history = not assigned_only and can_submit_purchase(actor)
    if assigned_only:
        statuses = {PurchaseStatus.SUBMITTED}
    elif can_read_history:
        statuses = {
            PurchaseStatus.SUBMITTED, PurchaseStatus.APPROVED, PurchaseStatus.RETURNED, PurchaseStatus.POSTED, PurchaseStatus.CANCELLED,
        }
    else:
        statuses = set()
        if can_post_purchase(actor):
            statuses.update((PurchaseStatus.APPROVED, PurchaseStatus.POSTED))
        if can_cancel_purchase(actor):
            statuses.update((PurchaseStatus.APPROVED, PurchaseStatus.CANCELLED))
        if not statuses:
            raise PurchaseReviewForbidden()
    purchase = Purchase.objects.select_for_update().filter(pk=purchase_id, status__in=statuses).first()
    if purchase is None:
        raise PurchaseReviewForbidden()
    if assigned_only:
        require_purchase_assignment(purchase, actor)
    files = _evidence_files(purchase)
    if can_read_history:
        returned = PurchaseReviewReturn.objects.filter(assignment__purchase_id=purchase.pk).values("assignment__version")
        revoked = PurchaseApprovalRevocation.objects.filter(approval__purchase_id=purchase.pk).values("approval__version")
        files = purchase.evidence_files.filter(Q(version=purchase.submitted_version) | Q(version__in=returned) | Q(version__in=revoked))
    fields = ["id", "purchase_id", "version", "filename", "size_bytes", "sha256"]
    if download:
        fields.append("content")
    item = files.only(*fields).filter(pk=evidence_id, kind=kind).first()
    if item is None:
        raise PurchaseReviewForbidden()
    if not download:
        return item, b""
    content = _verified_evidence_bytes(item)
    record_audit_event(
        user=actor, action=AuditAction.ACCESS_GRANTED, entity=AUDIT_ENTITIES[kind], entity_id=item.pk,
        reference=purchase.document_number, reason=f"{PurchaseEvidenceKind(kind).label} download authorized",
        new_state={"purchase_id": purchase_id, "version": item.version, "sha256": item.sha256},
    )
    return item, content
