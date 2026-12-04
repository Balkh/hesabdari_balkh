import logging

from django.db.models import F
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.catalog_api import BoundedSearchQuery
from core.draft_documents_api import save_draft_once
from core.draft_inputs import DraftInput
from documents.draft_forms import visible_draft_forms
from documents.models import DraftFormKind
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import BINDING_TARGET_SALE, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC
from .models import Sale, SaleStatus
from .services import SaleReviewConflict, submit_sale_for_review


SUBMIT_OPERATION = "sales.document.review.submit"
logger = logging.getLogger("core.requests")


class SubmissionInput(DraftInput):
    version = serializers.RegexField(regex=r"\A[0-9a-f]{64}\Z", trim_whitespace=False, max_length=64)


def sale_submission_details(request, sale):
    """Project submission metadata after the commercial detail access check."""
    origin = visible_draft_forms(request.user, DraftFormKind.SALE).filter(
        sale_id=sale.pk, completed_at__isnull=False,
    ).values("id", "revision").first()
    if request.method == "GET":
        logger.info("Submitted sale detail viewed sale_id=%s user_id=%s", sale.pk, request.user.pk)
    return {
        "submitted_at": sale.submitted_at,
        "submitted_by": sale.submitted_by.get_username(),
        "version": sale.submitted_version,
        "subtotal": str(sale.subtotal),
        "total_discount": str(sale.total_discount),
        "total": str(sale.total),
        "source_form": origin,
    }


@erp_operations(POST=OperationSpec(
    operation_id=SUBMIT_OPERATION, permission_key="sales.document.submit",
    binding_kind="OBJECT", target_kind=BINDING_TARGET_SALE,
    target_source=TARGET_URL_KWARG, target_kwarg="pk",
))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def submit(request, pk):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_SALE_REVIEW_RESTRICTED")
    try:
        return save_draft_once(
            request, SubmissionInput, lambda values: submit_sale_for_review(pk, user=request.user, **values),
            pk=pk, operation=SUBMIT_OPERATION, success_status=status.HTTP_200_OK,
        )
    except SaleReviewConflict as exc:
        return Response({"error": {"code": "sale_review_conflict", "message": str(exc)}},
                        status=status.HTTP_409_CONFLICT)
    except Sale.DoesNotExist:
        raise PermissionDenied("You do not have permission to perform this operation.")


@erp_operations(GET=OperationSpec(
    operation_id="sales.document.review.list", permission_key="sales.document.view",
    binding_kind="COLLECTION",
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def submitted_sales(request):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_SALE_REVIEW_RESTRICTED")
    query = BoundedSearchQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    params = query.validated_data
    rows = Sale.objects.filter(status=SaleStatus.SUBMITTED).order_by("-submitted_at", "-pk")
    if params["q"]:
        rows = rows.filter(document_number__icontains=params["q"])
    page, size = params["page"], params["page_size"]
    offset = (page - 1) * size
    results = rows.annotate(document_date=F("sale_date"), currency_code=F("currency__code")).values(
        "id", "document_number", "document_date", "currency_code", "status", "submitted_at",
    )[offset:offset + size]
    return Response({"count": rows.count(), "page": page, "page_size": size, "results": list(results)})
