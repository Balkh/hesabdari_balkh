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

from .evidence import PurchaseEvidenceUnavailable, attach_purchase_evidence, read_purchase_evidence
from .models import PurchaseEvidenceKind
from .review import REVIEW_PERMISSION, SUBMIT_PERMISSION, PurchaseReviewConflict, PurchaseReviewForbidden, can_submit_purchase


PURCHASE_TARGET = {"binding_kind": OBJECT, "target_kind": BINDING_TARGET_PURCHASE,
                   "target_source": TARGET_URL_KWARG, "target_kwarg": "pk"}


class EvidenceInput(serializers.Serializer):
    version = serializers.RegexField(regex=r"\A[0-9a-f]{64}\Z", trim_whitespace=False, max_length=64)
    file = serializers.FileField(max_length=180)


def _attach_view(kind, reference):
    denial = f"PURCHASE_{reference.upper()}_ACCESS_REQUIRED"

    @erp_operations(POST=OperationSpec(
        operation_id=f"purchases.document.{reference}.attach", permission_key=SUBMIT_PERMISSION, **PURCHASE_TARGET,
    ))
    @api_view(["POST"])
    @authentication_classes([SessionAuthentication])
    @parser_classes([EvidenceMultipartParser])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def attach(request, pk):
        if not can_submit_purchase(request.user):
            deny_scope(request, denial)
        data = request.data
        if set(data) != {"version", "file"} or any(len(data.getlist(field)) != 1 for field in data):
            raise ValidationError("Send one document version and one evidence file.")
        serializer = EvidenceInput(data=data)
        serializer.is_valid(raise_exception=True)
        try:
            evidence_id = attach_purchase_evidence(
                pk, kind=kind, version=serializer.validated_data["version"],
                upload=serializer.validated_data["file"], actor=request.user,
            )
        except PurchaseReviewForbidden:
            deny_scope(request, denial)
        except PurchaseReviewConflict as exc:
            return Response({"error": {"code": "purchase_review_conflict", "message": str(exc)}},
                            status=status.HTTP_409_CONFLICT)
        except EvidenceFileInvalid as exc:
            raise ValidationError({"file": [str(exc)]}) from exc
        return Response({"id": evidence_id})

    return attach


def _download_view(kind, reference, *, assigned_only=False):
    action = "assigned_download" if assigned_only else "download"
    denial = "PURCHASE_REVIEW_ASSIGNMENT_REQUIRED" if assigned_only else f"PURCHASE_{reference.upper()}_ACCESS_REQUIRED"

    @erp_operations(GET=OperationSpec(
        operation_id=f"purchases.document.{reference}.{action}",
        permission_key=REVIEW_PERMISSION if assigned_only else "purchases.document.view", **PURCHASE_TARGET,
    ))
    @api_view(["GET", "HEAD"])
    @authentication_classes([SessionAuthentication])
    @permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
    def download(request, pk, evidence_id):
        download = request.method == "GET"
        try:
            item, content = read_purchase_evidence(pk, evidence_id, kind=kind, actor=request.user, download=download,
                                                   assigned_only=assigned_only)
        except PurchaseReviewForbidden:
            deny_scope(request, denial)
        except PurchaseEvidenceUnavailable:
            return Response({"error": {"code": f"purchase_{reference}_unavailable",
                                       "message": f"{kind.label} is unavailable."}},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return evidence_download_response(item, content, download=download)

    return download


attach_invoice = _attach_view(PurchaseEvidenceKind.INVOICE, "invoice")
attach_receipt = _attach_view(PurchaseEvidenceKind.WAREHOUSE_RECEIPT, "receipt")
download_invoice = _download_view(PurchaseEvidenceKind.INVOICE, "invoice")
download_receipt = _download_view(PurchaseEvidenceKind.WAREHOUSE_RECEIPT, "receipt")
download_assigned_invoice = _download_view(PurchaseEvidenceKind.INVOICE, "invoice", assigned_only=True)
download_assigned_receipt = _download_view(PurchaseEvidenceKind.WAREHOUSE_RECEIPT, "receipt", assigned_only=True)
