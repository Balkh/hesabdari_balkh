import logging

from django.db import transaction
from django.db.models import Case, Exists, F, OuterRef, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.document_register import document_register_page
from core.draft_documents_api import save_draft_once
from core.draft_inputs import DraftInput
from core.draft_reference_labels import draft_reference_labels
from documents.draft_forms import visible_draft_forms
from documents.models import DraftFormKind
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import BINDING_TARGET_SALE, OBJECT, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, IsGMWithVerifiedMFA, RequireStrictRBAC
from .approval import APPROVE_OPERATION, REVOKE_APPROVAL_OPERATION
from .draft_inputs import sale_commercial_fields
from .evidence import ATTACH_EVIDENCE_OPERATION, INVOICE_ATTACHED, INVOICE_REQUIRED, PENDING_EVIDENCE, evidence_details
from .models import (
    CheckStatus, Sale, SaleApprovalRevocation, SaleEvidence, SaleLineWarehouseAllocation,
    SaleReviewAssignment, SaleReviewReturn, SaleStatus, WarehouseCheck,
)
from .posting import POST_OPERATION
from .services import (
    SALE_ASSIGN_REVIEW_PERMISSION, SALE_REVIEW_PERMISSION, SaleReviewConflict, SaleReviewForbidden,
    assign_sale_reviewer, current_sale_review_assignment, return_sale_for_correction, submit_sale_for_review,
)


SUBMIT_OPERATION = "sales.document.review.submit"
ASSIGN_OPERATION = "sales.document.review.assign"
RETURN_OPERATION = "sales.document.review.return"
POSTED_JOURNAL_PROJECTION = OperationSpec(
    operation_id="sales.document.posting.journal_reference",
    permission_key="accounting.journal.view",
    binding_kind=OBJECT, target_kind=BINDING_TARGET_SALE,
    target_source=TARGET_URL_KWARG, target_kwarg="pk",
)
logger = logging.getLogger("core.requests")


class SubmissionInput(DraftInput):
    version = serializers.RegexField(regex=r"\A[0-9a-f]{64}\Z", trim_whitespace=False, max_length=64)


class ReviewAssignmentInput(SubmissionInput):
    reviewer_username = serializers.CharField(max_length=150)
    previous_assignment_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1, allow_null=True)
    reason = serializers.CharField(max_length=500)


class ReviewReturnInput(SubmissionInput):
    assignment_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    reason = serializers.CharField(max_length=500)


def _assignment_details(assignment):
    if assignment is None:
        return None
    return {"id": assignment.pk, "reviewer": assignment.reviewer.get_username(),
            "assigned_at": assignment.assigned_at, "reason": assignment.reason}


def sale_submission_details(request, sale, *, include_source=True):
    """Project submission metadata after the commercial detail access check."""
    origin = None
    if include_source:
        origin = visible_draft_forms(request.user, DraftFormKind.SALE).filter(
            sale_id=sale.pk, completed_at__isnull=False,
        ).values("id", "revision").first()
    if request.method == "GET":
        logger.info("Commercial sale detail viewed sale_id=%s user_id=%s status=%s", sale.pk, request.user.pk, sale.status)
    details = {
        "submitted_at": sale.submitted_at,
        "submitted_by": sale.submitted_by.get_username(),
        "version": sale.submitted_version,
        "subtotal": str(sale.subtotal),
        "total_discount": str(sale.total_discount),
        "total": str(sale.total),
        "source_form": origin,
        "evidence": evidence_details(sale, sale.submitted_version),
    }
    if include_source and sale.status == SaleStatus.SUBMITTED:
        if HasErpOperation.allows_projection_for_operation(request, ATTACH_EVIDENCE_OPERATION):
            details["can_attach_evidence"] = True
        if IsGMWithVerifiedMFA().has_permission(request, None):
            if HasErpOperation.allows_projection_for_operation(request, ASSIGN_OPERATION):
                details["assign_review"] = {"current": _assignment_details(current_sale_review_assignment(sale))}
            if HasErpOperation.allows_projection_for_operation(request, APPROVE_OPERATION):
                details["can_approve"] = True
    if sale.status in (SaleStatus.APPROVED, SaleStatus.FINALIZED):
        approval = sale.commercial_approvals.select_related("approved_by").defer("submitted_snapshot").get(
            version=sale.submitted_version, revocation__isnull=True,
        )
        details["approval"] = {
            "id": approval.pk, "approved_at": approval.approved_at,
            "approved_by": approval.approved_by.get_username(), "invoice_id": approval.invoice_id,
        }
        if sale.status == SaleStatus.APPROVED:
            if (include_source and HasErpOperation.allows_projection_for_operation(request, REVOKE_APPROVAL_OPERATION)
                    and IsGMWithVerifiedMFA().has_permission(request, None)):
                details["can_revoke_approval"] = True
            if include_source and HasErpOperation.allows_projection_for_operation(request, POST_OPERATION):
                details["can_post"] = True
        else:
            posting = {"posted_at": sale.finalized_at}
            if HasErpOperation.allows_object_projection(request, POSTED_JOURNAL_PROJECTION):
                posting["journal_number"] = sale.journal_entry.number
            if HasErpOperation.allows_projection_for_operation(request, "warehouses.warehouse.collection.list"):
                checks = WarehouseCheck.objects.filter(
                    sale=sale, sale_line_id=OuterRef("sale_line_id"), warehouse_id=OuterRef("warehouse_id"),
                    status=CheckStatus.FINALIZED, reversal__isnull=True,
                ).order_by().values("sale_line_id", "warehouse_id").annotate(total=Sum("quantity")).values("total")
                posting["allocations"] = list(SaleLineWarehouseAllocation.objects.filter(
                    sale_line__sale=sale,
                ).order_by("sale_line_id", "warehouse_id").values(
                    "sale_line_id", "warehouse_id", "quantity",
                    warehouse_name=F("warehouse__name"), warehouse_name_fa=F("warehouse__name_fa"),
                    checked_quantity=Coalesce(Subquery(checks), Value(0)),
                ))
            details["posting"] = posting
    return details


def sale_return_details(sale):
    if not sale.submitted_version:
        return None
    returned = SaleReviewReturn.objects.filter(assignment__sale=sale).select_related(
        "assignment__reviewer",
    ).order_by("-id").first()
    revoked = SaleApprovalRevocation.objects.filter(approval__sale=sale).select_related(
        "approval", "revoked_by",
    ).defer("approval__submitted_snapshot").order_by("-id").first()
    if revoked is not None and (returned is None or revoked.revoked_at >= returned.returned_at):
        return {
            "version": revoked.approval.version,
            "reviewer": revoked.revoked_by.get_username(),
            "returned_at": revoked.revoked_at,
            "reason": revoked.reason,
            "approval_revoked": True,
            "evidence": evidence_details(sale, revoked.approval.version),
        }
    if returned is None:
        return None
    return {
        "version": returned.assignment.version,
        "reviewer": returned.assignment.reviewer.get_username(),
        "returned_at": returned.returned_at,
        "reason": returned.reason,
        "evidence": evidence_details(sale, returned.assignment.version),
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


@erp_operations(POST=OperationSpec(
    operation_id=ASSIGN_OPERATION, permission_key=SALE_ASSIGN_REVIEW_PERMISSION,
    binding_kind="OBJECT", target_kind=BINDING_TARGET_SALE,
    target_source=TARGET_URL_KWARG, target_kwarg="pk",
))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation, IsGMWithVerifiedMFA])
def assign_review(request, pk):
    try:
        return save_draft_once(
            request, ReviewAssignmentInput, lambda values: assign_sale_reviewer(pk, user=request.user, **values),
            pk=pk, operation=ASSIGN_OPERATION, success_status=status.HTTP_200_OK,
        )
    except SaleReviewConflict as exc:
        return Response({"error": {"code": "sale_review_conflict", "message": str(exc)}},
                        status=status.HTTP_409_CONFLICT)
    except Sale.DoesNotExist:
        raise PermissionDenied("You do not have permission to perform this operation.")


def sale_review_queue_page(request, rows, *, date="submitted_at"):
    invoice = SaleEvidence.objects.filter(sale_id=OuterRef("pk"), version=OuterRef("submitted_version"),
                                          kind=INVOICE_REQUIRED)
    rows = rows.annotate(evidence_state=Case(
        When(Exists(invoice), then=Value(INVOICE_ATTACHED)), default=Value(PENDING_EVIDENCE),
    ))
    return document_register_page(request, rows, date_field="sale_date", party_field="customer",
                                  order=(f"-{date}", "-pk"), extra_fields=(date, "evidence_state"))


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
    return sale_review_queue_page(request, Sale.objects.filter(status=SaleStatus.SUBMITTED))


def _assigned_sales(request):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_SALE_REVIEW_RESTRICTED")
    latest = SaleReviewAssignment.objects.filter(sale_id=OuterRef("pk"), version=OuterRef("submitted_version"))
    return Sale.objects.filter(status=SaleStatus.SUBMITTED).annotate(
        current_reviewer_id=Subquery(latest.values("reviewer_id")[:1]),
    ).filter(current_reviewer_id=request.user.pk)


@erp_operations(GET=OperationSpec(
    operation_id="sales.document.review.assigned_list", permission_key=SALE_REVIEW_PERMISSION, binding_kind="COLLECTION",
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def assigned_sales(request):
    return sale_review_queue_page(request, _assigned_sales(request))


@erp_operations(GET=OperationSpec(
    operation_id="sales.document.review.assigned_detail", permission_key=SALE_REVIEW_PERMISSION,
    binding_kind="OBJECT", target_kind=BINDING_TARGET_SALE, target_source=TARGET_URL_KWARG, target_kwarg="pk",
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def assigned_sale_detail(request, pk):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_SALE_REVIEW_RESTRICTED")
    with transaction.atomic():
        sale = Sale.objects.select_for_update(of=("self",)).select_related("currency").filter(
            pk=pk, status=SaleStatus.SUBMITTED,
        ).first()
        assignment = current_sale_review_assignment(sale) if sale is not None else None
        if assignment is not None and assignment.reviewer_id == request.user.pk:
            fields = sale_commercial_fields(sale)
            if fields is None:
                raise PermissionDenied("The assigned sale version is unavailable.")
            submission = sale_submission_details(request, sale, include_source=False)
            submission["assignment"] = _assignment_details(assignment)
            return Response({
                "id": sale.pk, "document_number": sale.document_number, "document_date": sale.sale_date,
                "currency_code": sale.currency.code, "status": sale.status, "submitted_at": sale.submitted_at,
                "review_fields": fields,
                "reference_labels": draft_reference_labels(request, fields), "submission": submission,
            })
    deny_scope(request, "SALE_REVIEW_ASSIGNMENT_REQUIRED")


@erp_operations(POST=OperationSpec(
    operation_id=RETURN_OPERATION, permission_key=SALE_REVIEW_PERMISSION,
    binding_kind="OBJECT", target_kind=BINDING_TARGET_SALE,
    target_source=TARGET_URL_KWARG, target_kwarg="pk",
))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def return_for_correction(request, pk):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_SALE_REVIEW_RESTRICTED")
    try:
        return save_draft_once(
            request, ReviewReturnInput, lambda values: return_sale_for_correction(pk, user=request.user, **values),
            pk=pk, operation=RETURN_OPERATION, success_status=status.HTTP_200_OK,
        )
    except SaleReviewForbidden:
        deny_scope(request, "SALE_REVIEW_ASSIGNMENT_REQUIRED")
    except SaleReviewConflict as exc:
        return Response({"error": {"code": "sale_review_conflict", "message": str(exc)}},
                        status=status.HTTP_409_CONFLICT)
