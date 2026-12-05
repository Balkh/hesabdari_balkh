from django.db.models import OuterRef, Subquery
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.draft_documents_api import save_draft_once
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import BINDING_TARGET_SALE, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, IsGMWithVerifiedMFA, RequireStrictRBAC

from .approval import (
    APPROVAL_PERMISSION, APPROVE_OPERATION, INVOICE_MATCHED, REVOKE_APPROVAL_OPERATION,
    approve_sale_version, revoke_sale_approval,
)
from .evidence import SALE_VIEW, SaleEvidenceUnavailable
from .models import Sale, SaleCommercialApproval, SaleStatus
from .review_views import SubmissionInput, sale_review_queue_page
from .services import SaleReviewConflict, SaleReviewForbidden

SALE_TARGET = {"binding_kind": "OBJECT", "target_kind": BINDING_TARGET_SALE,
               "target_source": TARGET_URL_KWARG, "target_kwarg": "pk"}
GM_PERMISSIONS = (IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation, IsGMWithVerifiedMFA)


class CommercialApprovalInput(SubmissionInput):
    invoice_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    invoice_check = serializers.ChoiceField(choices=[INVOICE_MATCHED])


class ApprovalRevocationInput(SubmissionInput):
    approval_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    reason = serializers.CharField(max_length=500)


def _apply(request, pk, input_class, operation, service):
    try:
        return save_draft_once(
            request, input_class, lambda values: service(pk, actor=request.user, **values),
            pk=pk, operation=operation, success_status=status.HTTP_200_OK,
        )
    except SaleReviewForbidden:
        deny_scope(request, "GM_SALE_APPROVAL_REQUIRED")
    except SaleReviewConflict as exc:
        return Response({"error": {"code": "sale_review_conflict", "message": str(exc)}},
                        status=status.HTTP_409_CONFLICT)
    except SaleEvidenceUnavailable:
        return Response({"error": {"code": "sale_evidence_unavailable", "message": "Evidence is unavailable."}},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)


@erp_operations(POST=OperationSpec(operation_id=APPROVE_OPERATION, permission_key=APPROVAL_PERMISSION, **SALE_TARGET))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes(GM_PERMISSIONS)
def approve(request, pk):
    return _apply(request, pk, CommercialApprovalInput, APPROVE_OPERATION, approve_sale_version)


@erp_operations(POST=OperationSpec(
    operation_id=REVOKE_APPROVAL_OPERATION, permission_key=APPROVAL_PERMISSION, **SALE_TARGET,
))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes(GM_PERMISSIONS)
def revoke_approval(request, pk):
    return _apply(request, pk, ApprovalRevocationInput, REVOKE_APPROVAL_OPERATION, revoke_sale_approval)


@erp_operations(GET=OperationSpec(
    operation_id="sales.document.commercial.list", permission_key=SALE_VIEW, binding_kind="COLLECTION",
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def approved_sales(request):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_SALE_REVIEW_RESTRICTED")
    active = SaleCommercialApproval.objects.filter(
        sale_id=OuterRef("pk"), version=OuterRef("submitted_version"), revocation__isnull=True,
    ).values("approved_at")[:1]
    sales = Sale.objects.filter(status=SaleStatus.APPROVED).annotate(approved_at=Subquery(active))
    return sale_review_queue_page(request, sales.filter(approved_at__isnull=False), date="approved_at")
