from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from core.evidence_files import EvidenceFileInvalid
from core.evidence_http import EvidenceMultipartParser, evidence_download_response
from security.master_visibility import deny_scope
from security.operation_registry import BINDING_TARGET_PURCHASE, OBJECT, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC

from .evidence import PurchaseInvoiceUnavailable, attach_purchase_invoice, read_purchase_invoice
from .review import PurchaseReviewConflict, PurchaseReviewForbidden, SUBMIT_PERMISSION, can_submit_purchase


PURCHASE_TARGET = {"binding_kind": OBJECT, "target_kind": BINDING_TARGET_PURCHASE,
                   "target_source": TARGET_URL_KWARG, "target_kwarg": "pk"}


class InvoiceInput(serializers.Serializer):
    version = serializers.RegexField(regex=r"\A[0-9a-f]{64}\Z", trim_whitespace=False, max_length=64)
    file = serializers.FileField(max_length=180)


@erp_operations(POST=OperationSpec(
    operation_id="purchases.document.invoice.attach", permission_key=SUBMIT_PERMISSION, **PURCHASE_TARGET,
))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([EvidenceMultipartParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def attach_invoice(request, pk):
    if not can_submit_purchase(request.user):
        deny_scope(request, "PURCHASE_INVOICE_ACCESS_REQUIRED")
    data = request.data
    if set(data) != {"version", "file"} or any(len(data.getlist(field)) != 1 for field in data):
        raise ValidationError("Send one document version and one invoice file.")
    serializer = InvoiceInput(data=data)
    serializer.is_valid(raise_exception=True)
    try:
        invoice_id = attach_purchase_invoice(
            pk, version=serializer.validated_data["version"], upload=serializer.validated_data["file"], actor=request.user,
        )
    except PurchaseReviewForbidden:
        deny_scope(request, "PURCHASE_INVOICE_ACCESS_REQUIRED")
    except PurchaseReviewConflict as exc:
        return Response({"error": {"code": "purchase_review_conflict", "message": str(exc)}},
                        status=status.HTTP_409_CONFLICT)
    except EvidenceFileInvalid as exc:
        raise ValidationError({"file": [str(exc)]}) from exc
    return Response({"id": invoice_id})


@erp_operations(GET=OperationSpec(
    operation_id="purchases.document.invoice.download", permission_key="purchases.document.view", **PURCHASE_TARGET,
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def download_invoice(request, pk, invoice_id):
    download = request.method == "GET"
    try:
        item, content = read_purchase_invoice(pk, invoice_id, actor=request.user, download=download)
    except PurchaseReviewForbidden:
        deny_scope(request, "PURCHASE_INVOICE_ACCESS_REQUIRED")
    except PurchaseInvoiceUnavailable:
        return Response({"error": {"code": "purchase_invoice_unavailable", "message": "Invoice is unavailable."}},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)
    return evidence_download_response(item, content, download=download)
