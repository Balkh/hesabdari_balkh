from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.draft_documents_api import save_draft_once
from core.draft_inputs import SubmissionInput
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import COLLECTION, OperationSpec, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC

from .evidence import PurchaseEvidenceUnavailable
from .models import Purchase, PurchaseStatus
from .posting import POST_OPERATION, PurchasePostingBlocked, post_approved_purchase, workflow_posting_exists
from .review import POST_PERMISSION, PurchaseReviewConflict, PurchaseReviewForbidden, can_post_purchase
from .review_views import PURCHASE_TARGET, purchase_review_queue_page


class PostPurchaseInput(SubmissionInput):
    approval_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)


@erp_operations(POST=OperationSpec(operation_id=POST_OPERATION, permission_key=POST_PERMISSION, **PURCHASE_TARGET))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def post_purchase(request, pk):
    if not can_post_purchase(request.user):
        deny_scope(request, "PURCHASE_POST_REQUIRES_AUTHORIZED_ACCOUNT")
    try:
        return save_draft_once(
            request, PostPurchaseInput, lambda values: post_approved_purchase(pk, actor=request.user, **values),
            pk=pk, operation=POST_OPERATION, success_status=status.HTTP_200_OK,
        )
    except PurchaseReviewForbidden:
        deny_scope(request, "PURCHASE_POST_REQUIRES_AUTHORIZED_ACCOUNT")
    except PurchaseReviewConflict as exc:
        return Response({"error": {"code": "purchase_review_conflict", "message": str(exc)}},
                        status=status.HTTP_409_CONFLICT)
    except PurchasePostingBlocked as exc:
        return Response({"error": {"code": exc.code, "message": str(exc)}}, status=status.HTTP_409_CONFLICT)
    except PurchaseEvidenceUnavailable:
        return Response({"error": {"code": "purchase_post_invoice", "message": "The approved supplier invoice is unavailable."}},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)


@erp_operations(GET=OperationSpec(
    operation_id="purchases.document.financial.list", permission_key="purchases.document.view", binding_kind=COLLECTION,
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def posted_purchases(request):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_PURCHASE_REVIEW_RESTRICTED")
    purchases = Purchase.objects.filter(workflow_posting_exists(), status=PurchaseStatus.POSTED, posted_at__isnull=False)
    return purchase_review_queue_page(request, purchases, date="posted_at")
