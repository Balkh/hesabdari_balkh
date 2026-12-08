from django.db.models import OuterRef, Subquery
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.draft_documents_api import save_draft_once
from core.draft_inputs import ApprovalRevocationInput, CommercialApprovalInput
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import COLLECTION, OperationSpec, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, IsGMWithVerifiedMFA, RequireStrictRBAC

from .approval import (
    APPROVAL_PERMISSION, APPROVE_OPERATION, REVOKE_APPROVAL_OPERATION, approve_purchase_version, revoke_purchase_approval,
)
from .evidence import PurchaseEvidenceUnavailable
from .models import Purchase, PurchaseCommercialApproval, PurchaseStatus
from .review import PurchaseReviewConflict, PurchaseReviewForbidden
from .review_views import PURCHASE_TARGET, purchase_review_queue_page


GM_PERMISSIONS = (IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation, IsGMWithVerifiedMFA)


def _apply(request, pk, input_class, operation, service):
    try:
        return save_draft_once(
            request, input_class, lambda values: service(pk, actor=request.user, **values),
            pk=pk, operation=operation, success_status=status.HTTP_200_OK,
        )
    except PurchaseReviewForbidden:
        deny_scope(request, "GM_PURCHASE_APPROVAL_REQUIRED")
    except PurchaseReviewConflict as exc:
        return Response({"error": {"code": "purchase_review_conflict", "message": str(exc)}},
                        status=status.HTTP_409_CONFLICT)
    except PurchaseEvidenceUnavailable:
        return Response({"error": {"code": "purchase_invoice_unavailable", "message": "The supplier invoice is unavailable."}},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)


@erp_operations(POST=OperationSpec(operation_id=APPROVE_OPERATION, permission_key=APPROVAL_PERMISSION, **PURCHASE_TARGET))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes(GM_PERMISSIONS)
def approve(request, pk):
    return _apply(request, pk, CommercialApprovalInput, APPROVE_OPERATION, approve_purchase_version)


@erp_operations(POST=OperationSpec(
    operation_id=REVOKE_APPROVAL_OPERATION, permission_key=APPROVAL_PERMISSION, **PURCHASE_TARGET,
))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes(GM_PERMISSIONS)
def revoke(request, pk):
    return _apply(request, pk, ApprovalRevocationInput, REVOKE_APPROVAL_OPERATION, revoke_purchase_approval)


@erp_operations(GET=OperationSpec(
    operation_id="purchases.document.commercial.list", permission_key="purchases.document.view", binding_kind=COLLECTION,
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def approved_purchases(request):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_PURCHASE_REVIEW_RESTRICTED")
    active = PurchaseCommercialApproval.objects.filter(
        purchase_id=OuterRef("pk"), version=OuterRef("submitted_version"), revocation__isnull=True,
    ).values("approved_at")[:1]
    purchases = Purchase.objects.filter(status=PurchaseStatus.APPROVED).annotate(approved_at=Subquery(active))
    return purchase_review_queue_page(request, purchases.filter(approved_at__isnull=False), date="approved_at")
