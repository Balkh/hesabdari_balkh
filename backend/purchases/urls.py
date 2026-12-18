from django.db.models import Q
from django.urls import path

from core.draft_documents_api import draft_document_views
from documents.draft_form_views import draft_form_views
from documents.models import DraftFormKind
from security.operation_registry import BINDING_TARGET_PURCHASE

from . import approval_views, evidence_views, landed_cost_views, posting_views, review_views
from .approval import CANCEL_OPERATION
from .draft_inputs import PurchaseDraftInput, PurchaseDraftPatch, edit_purchase_draft, purchase_draft_edit_fields, purchase_review_fields
from .models import Purchase, PurchaseStatus
from .physical_return_views import posted_return_refunds, purchase_returns, reverse_posted_return, reverse_posted_return_refund
from .posting import POST_OPERATION, workflow_posting_exists
from .review import purchase_review_version
from .services import create_purchase

draft_collection, draft_detail = draft_document_views(
    domain="purchases", model=Purchase, draft_status=PurchaseStatus.DRAFT,
    target_kind=BINDING_TARGET_PURCHASE, date_field="purchase_date", party_field="supplier",
    detail_fields=("delivery_mode",), create=create_purchase, create_input=PurchaseDraftInput,
    update=edit_purchase_draft, update_input=PurchaseDraftPatch, edit_fields=purchase_draft_edit_fields,
    submitted_statuses=(PurchaseStatus.SUBMITTED, PurchaseStatus.APPROVED, PurchaseStatus.POSTED, PurchaseStatus.CANCELLED),
    submitted_filter=~Q(status=PurchaseStatus.POSTED) | Q(workflow_posting_exists(), posted_at__isnull=False),
    review_version=purchase_review_version, inspect_submission_operations=(POST_OPERATION, CANCEL_OPERATION),
    review_fields=purchase_review_fields, submitted_details=review_views.purchase_submission_details,
    correction_status=PurchaseStatus.RETURNED, return_details=review_views.purchase_return_details,
)

form_collection, form_detail, form_complete, form_currencies = draft_form_views(
    domain="purchases", kind=DraftFormKind.PURCHASE, document_input=PurchaseDraftInput, create_document=create_purchase,
)

urlpatterns = [
    path("draft-forms/", form_collection, name="purchase-draft-form-collection"),
    path("draft-forms/currencies/", form_currencies, name="purchase-draft-form-currencies"),
    path("draft-forms/<int:pk>/", form_detail, name="purchase-draft-form-detail"),
    path("draft-forms/<int:pk>/complete/", form_complete, name="purchase-draft-form-complete"),
    path("drafts/", draft_collection, name="purchase-draft-collection"),
    path("drafts/<int:pk>/", draft_detail, name="purchase-draft-detail"),
    path("drafts/<int:pk>/submit/", review_views.submit, name="purchase-submit-for-review"),
    path("submitted/", review_views.submitted_purchases, name="submitted-purchases"),
    path("submitted/<int:pk>/assign-review/", review_views.assign_review, name="purchase-review-assign"),
    path("submitted/<int:pk>/approve/", approval_views.approve, name="purchase-commercial-approve"),
    path("approved/", approval_views.approved_purchases, name="commercially-approved-purchases"),
    path("approved/<int:pk>/revoke/", approval_views.revoke, name="purchase-commercial-revoke"),
    path("approved/<int:pk>/cancel/", approval_views.cancel, name="purchase-commercial-cancel"),
    path("cancelled/", approval_views.cancelled_purchases, name="cancelled-purchases"),
    path("approved/<int:pk>/post/", posting_views.post_purchase, name="purchase-financial-post"),
    path("posted/", posting_views.posted_purchases, name="financially-posted-purchases"),
    path("submitted/<int:pk>/invoices/", evidence_views.attach_invoice, name="purchase-invoice-attach"),
    path("submitted/<int:pk>/invoices/<int:evidence_id>/", evidence_views.download_invoice, name="purchase-invoice-download"),
    path("submitted/<int:pk>/receipts/", evidence_views.attach_receipt, name="purchase-receipt-attach"),
    path("submitted/<int:pk>/receipts/<int:evidence_id>/", evidence_views.download_receipt, name="purchase-receipt-download"),
    path("reviews/", review_views.assigned_purchases, name="purchase-assigned-reviews"),
    path("reviews/<int:pk>/", review_views.assigned_purchase_detail, name="purchase-assigned-review-detail"),
    path("reviews/<int:pk>/return/", review_views.return_for_correction, name="purchase-return-for-correction"),
    path("reviews/<int:pk>/invoices/<int:evidence_id>/", evidence_views.download_assigned_invoice,
         name="purchase-assigned-invoice-download"),
    path("reviews/<int:pk>/receipts/<int:evidence_id>/", evidence_views.download_assigned_receipt,
         name="purchase-assigned-receipt-download"),
    path("landed-costs/", landed_cost_views.landed_cost_collection, name="landed-cost-collection"),
    path("landed-costs/<int:pk>/", landed_cost_views.landed_cost_detail, name="landed-cost-detail"),
    path("landed-costs/<int:pk>/post/", landed_cost_views.landed_cost_post, name="landed-cost-post"),
    path("landed-costs/<int:pk>/reverse/", landed_cost_views.landed_cost_reverse, name="landed-cost-reverse"),
    path("posted/<int:pk>/returns/", purchase_returns, name="posted-purchase-returns"),
    path("posted/<int:pk>/returns/<int:return_id>/reverse/", reverse_posted_return, name="posted-purchase-return-reverse"),
    path("posted/<int:pk>/returns/<int:return_id>/refunds/", posted_return_refunds, name="posted-purchase-return-refunds"),
    path("posted/<int:pk>/returns/<int:return_id>/refunds/<int:refund_id>/reverse/", reverse_posted_return_refund,
         name="posted-purchase-return-refund-reverse"),
]
