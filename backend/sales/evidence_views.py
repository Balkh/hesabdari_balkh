from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from core.evidence_http import EvidenceMultipartParser, evidence_download_response
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import BINDING_TARGET_SALE, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC

from .evidence import (
    ATTACH_EVIDENCE_OPERATION, SALE_SUBMIT, SALE_VIEW, SaleEvidenceForbidden, SaleEvidenceUnavailable,
    attach_sale_evidence, read_sale_evidence,
)
from .models import SaleEvidenceKind
from .services import SALE_REVIEW_PERMISSION, SaleReviewConflict, SalesValidationError

SALE_TARGET = {"binding_kind": "OBJECT", "target_kind": BINDING_TARGET_SALE,
               "target_source": TARGET_URL_KWARG, "target_kwarg": "pk"}


class SaleEvidenceInput(serializers.Serializer):
    version = serializers.RegexField(regex=r"\A[0-9a-f]{64}\Z", trim_whitespace=False, max_length=64)
    kind = serializers.ChoiceField(choices=SaleEvidenceKind.values)
    file = serializers.FileField(max_length=180)


@erp_operations(POST=OperationSpec(operation_id=ATTACH_EVIDENCE_OPERATION, permission_key=SALE_SUBMIT, **SALE_TARGET))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([EvidenceMultipartParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def attach_evidence(request, pk):
    if keeper_limited(request.user):
        deny_scope(request, "SALE_EVIDENCE_ACCESS_REQUIRED")
    data = request.data
    if set(data) != {"version", "kind", "file"} or any(len(data.getlist(field)) != 1 for field in data):
        raise ValidationError("Send one version, one evidence category and one file.")
    serializer = SaleEvidenceInput(data=data)
    serializer.is_valid(raise_exception=True)
    values = serializer.validated_data
    try:
        evidence_id = attach_sale_evidence(
            pk, version=values["version"], kind=values["kind"], upload=values["file"], actor=request.user,
        )
    except SaleEvidenceForbidden:
        deny_scope(request, "SALE_EVIDENCE_ACCESS_REQUIRED")
    except SaleReviewConflict as exc:
        return Response({"error": {"code": "sale_review_conflict", "message": str(exc)}},
                        status=status.HTTP_409_CONFLICT)
    except SalesValidationError as exc:
        raise ValidationError({"file": [str(exc)]}) from exc
    return Response({"id": evidence_id})


def _download(request, pk, evidence_id, *, assigned_only):
    try:
        item, content = read_sale_evidence(
            pk, evidence_id, assigned_only=assigned_only, actor=request.user, download=request.method == "GET",
        )
    except SaleEvidenceForbidden:
        deny_scope(request, "SALE_EVIDENCE_ACCESS_REQUIRED")
    except SaleEvidenceUnavailable:
        return Response({"error": {"code": "sale_evidence_unavailable", "message": "Evidence is unavailable."}},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)
    return evidence_download_response(item, content, download=request.method == "GET")


@erp_operations(GET=OperationSpec(operation_id="sales.document.evidence.download", permission_key=SALE_VIEW, **SALE_TARGET))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def download_evidence(request, pk, evidence_id):
    return _download(request, pk, evidence_id, assigned_only=False)


@erp_operations(GET=OperationSpec(
    operation_id="sales.document.evidence.assigned_download", permission_key=SALE_REVIEW_PERMISSION, **SALE_TARGET,
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def download_assigned_evidence(request, pk, evidence_id):
    return _download(request, pk, evidence_id, assigned_only=True)
