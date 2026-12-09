from django.db.models import Exists, OuterRef
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.draft_documents_api import save_draft_once
from core.draft_inputs import DraftInput, MAX_DRAFT_LINES
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import BINDING_TARGET_SALE, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC

from .evidence import SALE_VIEW, SaleEvidenceUnavailable
from .models import Sale, SaleCommercialApproval, SaleStatus
from .posting import POST_OPERATION, SALE_POST, SalePostingBlocked, post_approved_sale
from .review_views import SubmissionInput, sale_review_queue_page
from .services import SaleReviewConflict, SaleReviewForbidden

MAX_POSTING_ALLOCATIONS = MAX_DRAFT_LINES * MAX_DRAFT_LINES


class WarehouseAllocationInput(DraftInput):
    line_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    warehouse_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    quantity = serializers.IntegerField(min_value=1, max_value=2**31 - 1)


class PostSaleInput(SubmissionInput):
    approval_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    allocations = WarehouseAllocationInput(many=True, allow_empty=False, max_length=MAX_POSTING_ALLOCATIONS)


@erp_operations(POST=OperationSpec(
    operation_id=POST_OPERATION, permission_key=SALE_POST, binding_kind="OBJECT",
    target_kind=BINDING_TARGET_SALE, target_source=TARGET_URL_KWARG, target_kwarg="pk",
))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def post_sale(request, pk):
    if keeper_limited(request.user):
        deny_scope(request, "SALE_POST_REQUIRES_AUTHORIZED_ACCOUNT")
    try:
        return save_draft_once(
            request, PostSaleInput, lambda values: post_approved_sale(pk, actor=request.user, **values),
            pk=pk, operation=POST_OPERATION, success_status=status.HTTP_200_OK,
        )
    except SaleReviewForbidden:
        deny_scope(request, "SALE_POST_REQUIRES_AUTHORIZED_ACCOUNT")
    except SaleReviewConflict as exc:
        return Response({"error": {"code": "sale_review_conflict", "message": str(exc)}}, status=status.HTTP_409_CONFLICT)
    except SalePostingBlocked as exc:
        return Response({"error": {"code": exc.code, "message": str(exc)}}, status=status.HTTP_409_CONFLICT)
    except SaleEvidenceUnavailable:
        return Response({"error": {"code": "sale_post_invoice", "message": "The approved invoice is unavailable."}},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)


@erp_operations(GET=OperationSpec(
    operation_id="sales.document.financial.list", permission_key=SALE_VIEW, binding_kind="COLLECTION",
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def posted_sales(request):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_SALE_REVIEW_RESTRICTED")
    approval = SaleCommercialApproval.objects.filter(
        sale_id=OuterRef("pk"), version=OuterRef("submitted_version"), revocation__isnull=True,
    )
    sales = Sale.objects.filter(
        Exists(approval), status=SaleStatus.FINALIZED, journal_entry__isnull=False, finalized_at__isnull=False,
    )
    return sale_review_queue_page(request, sales, date="finalized_at")
