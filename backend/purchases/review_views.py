from django.db.models import Case, Exists, OuterRef, Value, When
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.document_register import document_register_page
from core.draft_documents_api import save_draft_once
from core.draft_inputs import SubmissionInput
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import BINDING_TARGET_PURCHASE, COLLECTION, OBJECT, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC

from .evidence import INVOICE_ATTACHED, PENDING_EVIDENCE, REQUIRED_PURCHASE_EVIDENCE, purchase_evidence
from .models import Purchase, PurchaseEvidence, PurchaseStatus
from .review import (
    PurchaseReviewConflict, PurchaseReviewForbidden, SUBMIT_OPERATION, SUBMIT_PERMISSION,
    can_submit_purchase, submit_purchase_for_review,
)


def purchase_submission_details(request, purchase):
    can_attach = can_submit_purchase(request.user)
    evidence = purchase_evidence(purchase, can_access_files=can_attach)
    return {
        "version": purchase.submitted_version,
        "submitted_at": purchase.submitted_at,
        "submitted_by": purchase.submitted_by.get_username(),
        "subtotal": str(purchase.subtotal), "discount": str(purchase.discount),
        "freight": str(purchase.freight), "total": str(purchase.total),
        "evidence_state": evidence["state"],
        "evidence": evidence,
        "can_attach_evidence": can_attach,
    }


@erp_operations(POST=OperationSpec(
    operation_id=SUBMIT_OPERATION, permission_key=SUBMIT_PERMISSION, binding_kind=OBJECT,
    target_kind=BINDING_TARGET_PURCHASE, target_source=TARGET_URL_KWARG, target_kwarg="pk",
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
    invoices = PurchaseEvidence.objects.filter(
        purchase_id=OuterRef("pk"), version=OuterRef("submitted_version"), kind=REQUIRED_PURCHASE_EVIDENCE,
    )
    rows = Purchase.objects.filter(status=PurchaseStatus.SUBMITTED).annotate(evidence_state=Case(
        When(Exists(invoices), then=Value(INVOICE_ATTACHED)), default=Value(PENDING_EVIDENCE),
    ))
    return document_register_page(request, rows, date_field="purchase_date", party_field="supplier",
                                  order=("-submitted_at", "-pk"), extra_fields=("submitted_at", "evidence_state"))
