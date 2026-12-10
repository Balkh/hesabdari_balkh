from django.db import transaction
from django.db.models import Case, Exists, OuterRef, Subquery, Value, When
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.document_register import document_register_page
from core.draft_documents_api import save_draft_once
from core.draft_inputs import ReviewAssignmentInput, ReviewReturnInput, SubmissionInput
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import BINDING_TARGET_PURCHASE, COLLECTION, OBJECT, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, IsGMWithVerifiedMFA, RequireStrictRBAC

from .approval import APPROVE_OPERATION, CANCEL_OPERATION, REVOKE_APPROVAL_OPERATION, active_purchase_approval
from .draft_inputs import purchase_draft_edit_fields
from .evidence import INVOICE_ATTACHED, PENDING_EVIDENCE, REQUIRED_PURCHASE_EVIDENCE, purchase_evidence
from .models import (
    Purchase, PurchaseApprovalRevocation, PurchaseCancellation, PurchaseEvidence, PurchaseFinancialPosting, PurchaseReviewAssignment,
    PurchaseReviewReturn, PurchaseStatus,
)
from .posting import POST_OPERATION
from .review import (
    ASSIGN_REVIEW_OPERATION, ASSIGN_REVIEW_PERMISSION, RETURN_OPERATION, REVIEW_PERMISSION,
    assign_purchase_reviewer, can_cancel_purchase, can_post_purchase, can_review_purchase,
    PurchaseReviewConflict, PurchaseReviewForbidden, SUBMIT_OPERATION, SUBMIT_PERMISSION,
    can_submit_purchase, current_purchase_review_assignment, require_purchase_assignment, return_purchase_for_correction,
    submit_purchase_for_review,
)


PURCHASE_TARGET = {"binding_kind": OBJECT, "target_kind": BINDING_TARGET_PURCHASE,
                   "target_source": TARGET_URL_KWARG, "target_kwarg": "pk"}
POSTED_JOURNAL_PROJECTION = OperationSpec(
    operation_id="purchases.document.posting.journal_reference", permission_key="accounting.journal.view", **PURCHASE_TARGET,
)


def _assignment_details(assignment):
    if assignment is None:
        return None
    return {"id": assignment.pk, "reviewer": assignment.reviewer.get_username(),
            "assigned_at": assignment.assigned_at, "reason": assignment.reason}


def purchase_submission_details(request, purchase, *, assignment=None):
    can_submit = assignment is None and can_submit_purchase(request.user)
    after_approval = purchase.status in (PurchaseStatus.APPROVED, PurchaseStatus.POSTED, PurchaseStatus.CANCELLED)
    can_post = (purchase.status in (PurchaseStatus.APPROVED, PurchaseStatus.POSTED)
                and can_post_purchase(request.user) and HasErpOperation.allows_projection_for_operation(request, POST_OPERATION))
    can_cancel = (purchase.status in (PurchaseStatus.APPROVED, PurchaseStatus.CANCELLED)
                  and can_cancel_purchase(request.user) and HasErpOperation.allows_projection_for_operation(request, CANCEL_OPERATION))
    can_read = assignment is not None or can_submit or can_post or can_cancel
    can_attach = can_submit and purchase.status == PurchaseStatus.SUBMITTED
    evidence = purchase_evidence(purchase, can_access_files=can_read)
    details = {
        "version": purchase.submitted_version,
        "submitted_at": purchase.submitted_at,
        "submitted_by": purchase.submitted_by.get_username(),
        "subtotal": str(purchase.subtotal), "discount": str(purchase.discount),
        "freight": str(purchase.freight), "total": str(purchase.total),
        "evidence_state": evidence["state"],
        "evidence": evidence,
        "can_read_evidence": can_read,
        "can_attach_evidence": can_attach,
    }
    if assignment is not None:
        details["assignment"] = _assignment_details(assignment)
    else:
        is_gm = IsGMWithVerifiedMFA().has_permission(request, None)
        if purchase.status == PurchaseStatus.SUBMITTED and is_gm:
            if HasErpOperation.allows_projection_for_operation(request, ASSIGN_REVIEW_OPERATION):
                details["assign_review"] = {"current": _assignment_details(current_purchase_review_assignment(purchase))}
            if can_read and HasErpOperation.allows_projection_for_operation(request, APPROVE_OPERATION):
                details["can_approve"] = True
        elif after_approval:
            approval = active_purchase_approval(purchase)
            if approval is None:
                raise PermissionDenied("The approved purchase version is unavailable.")
            details["approval"] = {
                "id": approval.pk, "approved_at": approval.approved_at,
                "approved_by": approval.approved_by.get_username(), "invoice_id": approval.invoice_id,
            }
            if purchase.status == PurchaseStatus.APPROVED:
                if is_gm and HasErpOperation.allows_projection_for_operation(request, REVOKE_APPROVAL_OPERATION):
                    details["can_revoke_approval"] = True
                if can_post:
                    details["can_post"] = True
                if can_cancel:
                    details["can_cancel"] = True
            elif purchase.status == PurchaseStatus.POSTED:
                posting = PurchaseFinancialPosting.objects.select_related("journal_entry", "posted_by").get(approval=approval)
                details["posting"] = {"posted_at": purchase.posted_at, "posted_by": posting.posted_by.get_username()}
                if HasErpOperation.allows_object_projection(request, POSTED_JOURNAL_PROJECTION):
                    details["posting"]["journal_number"] = posting.journal_entry.number
            else:
                cancellation = PurchaseCancellation.objects.select_related("cancelled_by").filter(approval=approval).first()
                if cancellation is None:
                    raise PermissionDenied("The purchase cancellation record is unavailable.")
                details["cancellation"] = {
                    "cancelled_at": cancellation.cancelled_at, "cancelled_by": cancellation.cancelled_by.get_username(),
                    "reason": cancellation.reason,
                }
    return details


def purchase_return_details(request, purchase):
    returned = PurchaseReviewReturn.objects.filter(assignment__purchase=purchase).select_related(
        "assignment__reviewer",
    ).defer("submitted_snapshot").order_by("-id").first()
    revoked = PurchaseApprovalRevocation.objects.filter(approval__purchase=purchase).select_related(
        "approval", "revoked_by",
    ).defer("approval__submitted_snapshot").order_by("-id").first()
    if revoked is not None and (returned is None or revoked.revoked_at >= returned.returned_at):
        details = {"version": revoked.approval.version, "reviewer": revoked.revoked_by.get_username(),
                   "returned_at": revoked.revoked_at, "reason": revoked.reason, "approval_revoked": True}
    elif returned is not None:
        details = {"version": returned.assignment.version, "reviewer": returned.assignment.reviewer.get_username(),
                   "returned_at": returned.returned_at, "reason": returned.reason}
    else:
        return None
    details["evidence"] = purchase_evidence(
        purchase, can_access_files=can_submit_purchase(request.user), version=details["version"],
    )
    return details


def purchase_review_queue_page(request, rows, *, date="submitted_at"):
    invoices = PurchaseEvidence.objects.filter(
        purchase_id=OuterRef("pk"), version=OuterRef("submitted_version"), kind=REQUIRED_PURCHASE_EVIDENCE,
    )
    rows = rows.annotate(evidence_state=Case(
        When(Exists(invoices), then=Value(INVOICE_ATTACHED)), default=Value(PENDING_EVIDENCE),
    ))
    return document_register_page(request, rows, date_field="purchase_date", party_field="supplier",
                                  order=(f"-{date}", "-pk"), extra_fields=(date, "evidence_state"))


def _assigned_reference_labels(purchase):
    # The reviewer only receives identities referenced by the assigned document.
    labels = {
        f"supplier:{purchase.supplier_id}": {"value": str(purchase.supplier_id), "name": purchase.supplier.name,
                                              "name_fa": purchase.supplier.name_fa},
        f"warehouse:{purchase.warehouse_id}": {"value": str(purchase.warehouse_id), "name": purchase.warehouse.name,
                                                "name_fa": purchase.warehouse.name_fa},
    }
    for line in purchase.lines.select_related("product"):
        product = line.product
        labels[f"product:{product.pk}"] = {"value": str(product.pk), "name": product.name,
                                           "name_fa": product.name_fa, "code": product.code}
    return labels


@erp_operations(POST=OperationSpec(
    operation_id=SUBMIT_OPERATION, permission_key=SUBMIT_PERMISSION, **PURCHASE_TARGET,
))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def submit(request, pk):
    if not can_submit_purchase(request.user):
        deny_scope(request, "PURCHASE_SUBMISSION_ACCESS_DENIED")
    try:
        return save_draft_once(
            request, SubmissionInput, lambda values: submit_purchase_for_review(pk, actor=request.user, **values),
            pk=pk, operation=SUBMIT_OPERATION, success_status=status.HTTP_200_OK,
        )
    except (Purchase.DoesNotExist, PurchaseReviewForbidden):
        deny_scope(request, "PURCHASE_SUBMISSION_ACCESS_DENIED")
    except PurchaseReviewConflict as exc:
        return Response({"error": {"code": "purchase_review_conflict", "message": str(exc)}},
                        status=status.HTTP_409_CONFLICT)


@erp_operations(GET=OperationSpec(
    operation_id="purchases.document.review.list", permission_key="purchases.document.view", binding_kind=COLLECTION,
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def submitted_purchases(request):
    if keeper_limited(request.user):
        deny_scope(request, "KEEPER_PURCHASE_REVIEW_RESTRICTED")
    return purchase_review_queue_page(request, Purchase.objects.filter(status=PurchaseStatus.SUBMITTED))


@erp_operations(POST=OperationSpec(
    operation_id=ASSIGN_REVIEW_OPERATION, permission_key=ASSIGN_REVIEW_PERMISSION, **PURCHASE_TARGET,
))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, IsGMWithVerifiedMFA, HasErpOperation])
def assign_review(request, pk):
    try:
        return save_draft_once(
            request, ReviewAssignmentInput, lambda values: assign_purchase_reviewer(pk, actor=request.user, **values),
            pk=pk, operation=ASSIGN_REVIEW_OPERATION, success_status=status.HTTP_200_OK,
        )
    except PurchaseReviewForbidden:
        deny_scope(request, "PURCHASE_REVIEW_ASSIGNMENT_DENIED")
    except PurchaseReviewConflict as exc:
        return Response({"error": {"code": "purchase_review_conflict", "message": str(exc)}},
                        status=status.HTTP_409_CONFLICT)


@erp_operations(GET=OperationSpec(
    operation_id="purchases.document.review.assigned_list", permission_key=REVIEW_PERMISSION, binding_kind=COLLECTION,
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def assigned_purchases(request):
    if not can_review_purchase(request.user):
        deny_scope(request, "PURCHASE_REVIEW_ASSIGNMENT_REQUIRED")
    latest = PurchaseReviewAssignment.objects.filter(purchase_id=OuterRef("pk"), version=OuterRef("submitted_version"))
    rows = Purchase.objects.filter(status=PurchaseStatus.SUBMITTED).alias(
        active_reviewer_id=Subquery(latest.values("reviewer_id")[:1]),
    ).filter(active_reviewer_id=request.user.pk)
    return purchase_review_queue_page(request, rows)


@erp_operations(GET=OperationSpec(
    operation_id="purchases.document.review.assigned_detail", permission_key=REVIEW_PERMISSION, **PURCHASE_TARGET,
))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def assigned_purchase_detail(request, pk):
    try:
        with transaction.atomic():
            purchase = Purchase.objects.select_for_update(of=("self",)).select_related(
                "currency", "supplier", "warehouse", "submitted_by",
            ).filter(pk=pk, status=PurchaseStatus.SUBMITTED).first()
            if purchase is None:
                raise PurchaseReviewForbidden()
            assignment = require_purchase_assignment(purchase, request.user)
            fields = purchase_draft_edit_fields(purchase)
            if fields is None:
                raise PurchaseReviewForbidden()
            return Response({
                "id": purchase.pk, "document_number": purchase.document_number, "document_date": purchase.purchase_date,
                "currency_code": purchase.currency.code, "status": purchase.status, "submitted_at": purchase.submitted_at,
                "review_fields": fields, "reference_labels": _assigned_reference_labels(purchase),
                "submission": purchase_submission_details(request, purchase, assignment=assignment),
            })
    except PurchaseReviewForbidden:
        deny_scope(request, "PURCHASE_REVIEW_ASSIGNMENT_REQUIRED")


@erp_operations(POST=OperationSpec(
    operation_id=RETURN_OPERATION, permission_key=REVIEW_PERMISSION, **PURCHASE_TARGET,
))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def return_for_correction(request, pk):
    if not can_review_purchase(request.user):
        deny_scope(request, "PURCHASE_REVIEW_ASSIGNMENT_REQUIRED")
    try:
        return save_draft_once(
            request, ReviewReturnInput, lambda values: return_purchase_for_correction(pk, actor=request.user, **values),
            pk=pk, operation=RETURN_OPERATION, success_status=status.HTTP_200_OK,
        )
    except PurchaseReviewForbidden:
        deny_scope(request, "PURCHASE_REVIEW_ASSIGNMENT_REQUIRED")
    except PurchaseReviewConflict as exc:
        return Response({"error": {"code": "purchase_review_conflict", "message": str(exc)}},
                        status=status.HTTP_409_CONFLICT)
