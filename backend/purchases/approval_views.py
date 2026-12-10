from django.db.models import OuterRef, Subquery
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.draft_documents_api import save_draft_once
from core.draft_inputs import ApprovalReasonInput, CommercialApprovalInput
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import COLLECTION, OperationSpec, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, IsGMWithVerifiedMFA, RequireStrictRBAC

from .approval import (
    APPROVAL_PERMISSION, APPROVE_OPERATION, CANCEL_OPERATION, REVOKE_APPROVAL_OPERATION,
    approve_purchase_version, cancel_approved_purchase, revoke_purchase_approval,
)
from .evidence import PurchaseEvidenceUnavailable
from .models import Purchase, PurchaseCancellation, PurchaseCommercialApproval, PurchaseStatus
from .review import CANCEL_PERMISSION, PurchaseReviewConflict, PurchaseReviewForbidden, can_cancel_purchase
from .review_views import PURCHASE_TARGET, purchase_review_queue_page


WORKFLOW_PERMISSIONS = (IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation)
GM_PERMISSIONS = (*WORKFLOW_PERMISSIONS, IsGMWithVerifiedMFA)


def _apply(request, pk, input_class, operation, service, *, denial="GM_PURCHASE_APPROVAL_REQUIRED"):
    try:
        return save_draft_once(
            request, input_class, lambda values: service(pk, actor=request.user, **values),
            pk=pk, operation=operation, success_status=status.HTTP_200_OK,
        )
    except PurchaseReviewForbidden:
        deny_scope(request, denial)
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
    return _apply(request, pk, ApprovalReasonInput, REVOKE_APPROVAL_OPERATION, revoke_purchase_approval)


@erp_operations(POST=OperationSpec(operation_id=CANCEL_OPERATION, permission_key=CANCEL_PERMISSION, **PURCHASE_TARGET))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes(WORKFLOW_PERMISSIONS)
def cancel(request, pk):
    denial = "PURCHASE_CANCELLATION_REQUIRES_AUTHORIZED_ACCOUNT"
    if not can_cancel_purchase(request.user):
        deny_scope(request, denial)
    return _apply(request, pk, ApprovalReasonInput, CANCEL_OPERATION, cancel_approved_purchase, denial=denial)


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


@erp_operations(GET=OperationSpec(
    operation_id="purchases.document.commercial.cancelled_list", permission_key="purchases.document.view", binding_kind=COLLECTION,
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes(WORKFLOW_PERMISSIONS)
def cancelled_purchases(request):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_PURCHASE_REVIEW_RESTRICTED")
    cancellations = PurchaseCancellation.objects.filter(
        approval__purchase_id=OuterRef("pk"), approval__version=OuterRef("submitted_version"),
        approval__revocation__isnull=True,
    ).values("cancelled_at")[:1]
    purchases = Purchase.objects.filter(status=PurchaseStatus.CANCELLED).annotate(cancelled_at=Subquery(cancellations))
    return purchase_review_queue_page(request, purchases.filter(cancelled_at__isnull=False), date="cancelled_at")
