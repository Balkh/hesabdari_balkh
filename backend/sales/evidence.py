"""Version-bound evidence for the submitted ordinary-sale workflow."""
import hashlib
import logging
import unicodedata
from pathlib import PurePath

from django.db import transaction

from security.authorization import has_live_unscoped_grant
from security.master_visibility import keeper_limited
from security.models import AuditAction
from security.services import record_audit_event

from .models import Sale, SaleEvidence, SaleEvidenceKind, SaleStatus
from .services import SALE_REVIEW_PERMISSION, SaleReviewConflict, SalesValidationError, current_sale_review_assignment

MAX_EVIDENCE_BYTES = 5 * 1024 * 1024
MAX_EVIDENCE_FILES = 10
INVOICE_REQUIRED = SaleEvidenceKind.INVOICE
PENDING_EVIDENCE = "PENDING_EVIDENCE"
INVOICE_ATTACHED = "INVOICE_ATTACHED"
ATTACH_EVIDENCE_OPERATION = "sales.document.evidence.attach"
SIGNATURES = {
    ".pdf": (b"%PDF-", b"%%EOF"),
    ".png": (b"\x89PNG\r\n\x1a\n", b"\x00\x00\x00\x00IEND\xaeB`\x82"),
    ".jpg": (b"\xff\xd8\xff", b"\xff\xd9"),
    ".jpeg": (b"\xff\xd8\xff", b"\xff\xd9"),
}
SALE_VIEW = "sales.document.view"
SALE_EDIT = "sales.document.edit_draft"
SALE_SUBMIT = "sales.document.submit"
logger = logging.getLogger("core.requests")


class SaleEvidenceForbidden(RuntimeError):
    pass


class SaleEvidenceUnavailable(RuntimeError):
    pass


def _evidence_files(sale, version):
    return sale.evidence_files.filter(version=version)


def evidence_details(sale, version):
    files = list(_evidence_files(sale, version).order_by("-id").values(
        "id", "kind", "filename", "size_bytes", "uploaded_at",
    ))
    return {
        "version": version,
        "state": INVOICE_ATTACHED if any(item["kind"] == INVOICE_REQUIRED for item in files) else PENDING_EVIDENCE,
        "files": files,
    }


def _read_upload(upload):
    filename = unicodedata.normalize("NFC", upload.name)
    extension = PurePath(filename).suffix.lower()
    if (not 1 <= len(filename) <= 180 or "/" in filename or "\\" in filename or
            any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in filename)):
        raise SalesValidationError("Use a valid file name of up to 180 characters.")
    if extension not in SIGNATURES:
        raise SalesValidationError("Choose a PDF, PNG or JPEG file.")
    if not 1 <= upload.size <= MAX_EVIDENCE_BYTES:
        raise SalesValidationError("Evidence files must be between 1 byte and 5 MiB.")
    content = upload.read(MAX_EVIDENCE_BYTES + 1)
    start, end = SIGNATURES[extension]
    tail = content.rstrip() if extension == ".pdf" else content
    if len(content) != upload.size or len(content) <= len(start) + len(end) or not (
        content.startswith(start) and tail.endswith(end)
    ):
        raise SalesValidationError("The file does not match its PDF, PNG or JPEG extension.")
    return filename, content


def _verified_evidence_bytes(item):
    content = bytes(item.content)
    if len(content) != item.size_bytes or hashlib.sha256(content).hexdigest() != item.sha256:
        logger.error("Sale evidence integrity check failed sale_id=%s evidence_id=%s", item.sale_id, item.pk)
        raise SaleEvidenceUnavailable()
    return content


def verified_sale_invoice(sale, invoice_id):
    invoice = _evidence_files(sale, sale.submitted_version).filter(pk=invoice_id, kind=INVOICE_REQUIRED).first()
    if invoice is None:
        raise SalesValidationError("Select a sales invoice attached to this exact version.")
    _verified_evidence_bytes(invoice)
    return invoice


@transaction.atomic
def attach_sale_evidence(sale_id, *, version, kind, upload, actor):
    sale = Sale.objects.select_for_update().filter(pk=sale_id).first()
    if (sale is None or keeper_limited(actor) or not has_live_unscoped_grant(actor, SALE_VIEW)
            or not has_live_unscoped_grant(actor, SALE_SUBMIT)):
        raise SaleEvidenceForbidden()
    if sale.status != SaleStatus.SUBMITTED or sale.submitted_version != version:
        raise SaleReviewConflict("Reload the submitted version before attaching evidence.")
    if kind not in SaleEvidenceKind.values:
        raise SalesValidationError("Choose a supported evidence category.")
    filename, content = _read_upload(upload)
    digest = hashlib.sha256(content).hexdigest()
    files = _evidence_files(sale, version)
    existing = files.only("id").filter(kind=kind, sha256=digest).first()
    if existing is not None:
        return existing.pk
    count = files.count()
    if count >= MAX_EVIDENCE_FILES or (count == MAX_EVIDENCE_FILES - 1 and kind != INVOICE_REQUIRED
                                       and not files.filter(kind=INVOICE_REQUIRED).exists()):
        raise SalesValidationError("This version already has the maximum number of evidence files.")

    item = SaleEvidence.objects.create(
        sale=sale, version=version, kind=kind, filename=filename,
        size_bytes=len(content), sha256=digest, uploaded_by=actor, content=content,
    )
    record_audit_event(
        user=actor, action=AuditAction.CREATE, entity="SaleEvidence", entity_id=item.pk,
        reference=sale.document_number, reason="Evidence attached to submitted sale version",
        new_state={"sale_id": sale.pk, "version": version, "kind": kind,
                   "size_bytes": item.size_bytes, "sha256": digest},
    )
    return item.pk


@transaction.atomic
def read_sale_evidence(sale_id, evidence_id, *, assigned_only, actor, download):
    sale = Sale.objects.select_for_update().filter(
        pk=sale_id, status__in=(SaleStatus.SUBMITTED, SaleStatus.APPROVED, SaleStatus.RETURNED, SaleStatus.FINALIZED),
    ).exclude(submitted_version="").first()
    if sale is None or keeper_limited(actor):
        raise SaleEvidenceForbidden()
    files = sale.evidence_files
    if assigned_only:
        assignment = current_sale_review_assignment(sale) if sale.status == SaleStatus.SUBMITTED else None
        if (assignment is None or assignment.reviewer_id != actor.pk
                or not has_live_unscoped_grant(actor, SALE_REVIEW_PERMISSION)):
            raise SaleEvidenceForbidden()
        files = _evidence_files(sale, sale.submitted_version)
    elif not has_live_unscoped_grant(actor, SALE_VIEW) or not (
        has_live_unscoped_grant(actor, SALE_EDIT) or has_live_unscoped_grant(actor, SALE_SUBMIT)
    ):
        raise SaleEvidenceForbidden()

    item = files.filter(pk=evidence_id).first()
    if item is None:
        raise SaleEvidenceForbidden()
    content = _verified_evidence_bytes(item)
    if download:
        record_audit_event(
            user=actor, action=AuditAction.ACCESS_GRANTED, entity="SaleEvidence", entity_id=item.pk,
            reference=sale.document_number, reason="Sale evidence download authorized",
            new_state={"sale_id": sale.pk, "version": item.version, "sha256": item.sha256},
        )
    return item, content
