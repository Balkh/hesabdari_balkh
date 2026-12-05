from django.db.models import Q
from django.urls import path

from core.draft_documents_api import draft_document_views
from documents.draft_form_views import draft_form_views
from documents.models import DraftFormKind
from security.operation_registry import BINDING_TARGET_SALE

from . import approval_views, evidence_views, posting_views, review_views, warehouse_check_views
from .draft_inputs import SaleDraftInput, SaleDraftPatch, sale_commercial_fields, sale_draft_edit_fields
from .models import Sale, SaleStatus
from .services import create_sale, sale_review_version, update_sale_draft

draft_collection, draft_detail = draft_document_views(
    domain="sales", model=Sale, draft_status=SaleStatus.DRAFT,
    target_kind=BINDING_TARGET_SALE, date_field="sale_date", party_field="customer",
    detail_fields=("sale_type", "channel", "payment_mode"),
    create=create_sale, create_input=SaleDraftInput,
    update=update_sale_draft, update_input=SaleDraftPatch, edit_fields=sale_draft_edit_fields,
    submitted_statuses=(SaleStatus.SUBMITTED, SaleStatus.APPROVED, SaleStatus.FINALIZED),
    submitted_filter=~Q(submitted_version=""),
    review_version=sale_review_version, review_fields=sale_commercial_fields,
    submitted_details=review_views.sale_submission_details,
    correction_status=SaleStatus.RETURNED, return_details=review_views.sale_return_details,
)

form_collection, form_detail, form_complete, form_currencies = draft_form_views(
    domain="sales", kind=DraftFormKind.SALE, document_input=SaleDraftInput, create_document=create_sale,
)

urlpatterns = [
    path("draft-forms/", form_collection, name="sale-draft-form-collection"),
    path("draft-forms/currencies/", form_currencies, name="sale-draft-form-currencies"),
    path("draft-forms/<int:pk>/", form_detail, name="sale-draft-form-detail"),
    path("draft-forms/<int:pk>/complete/", form_complete, name="sale-draft-form-complete"),
    path("drafts/", draft_collection, name="sale-draft-collection"),
    path("drafts/<int:pk>/", draft_detail, name="sale-draft-detail"),
    path("drafts/<int:pk>/submit/", review_views.submit, name="sale-submit-for-review"),
    path("drafts/<int:pk>/evidence/", evidence_views.attach_evidence, name="sale-attach-evidence"),
    path("drafts/<int:pk>/evidence/<int:evidence_id>/", evidence_views.download_evidence, name="sale-download-evidence"),
    path("submitted/", review_views.submitted_sales, name="submitted-sales"),
    path("submitted/<int:pk>/assign-review/", review_views.assign_review, name="sale-assign-review"),
    path("submitted/<int:pk>/approve/", approval_views.approve, name="sale-commercial-approve"),
    path("approved/", approval_views.approved_sales, name="commercially-approved-sales"),
    path("approved/<int:pk>/revoke/", approval_views.revoke_approval, name="sale-commercial-revoke"),
    path("approved/<int:pk>/post/", posting_views.post_sale, name="sale-financial-post"),
    path("posted/", posting_views.posted_sales, name="financially-posted-sales"),
    path("warehouses/<int:pk>/checks/", warehouse_check_views.warehouse_checks, name="sale-warehouse-checks"),
    path("warehouses/<int:pk>/handovers/", warehouse_check_views.warehouse_handovers, name="sale-warehouse-handovers"),
    path("reviews/", review_views.assigned_sales, name="sales-assigned-for-review"),
    path("reviews/<int:pk>/", review_views.assigned_sale_detail, name="sales-assigned-review-detail"),
    path("reviews/<int:pk>/return/", review_views.return_for_correction, name="sales-return-for-correction"),
    path("reviews/<int:pk>/evidence/<int:evidence_id>/", evidence_views.download_assigned_evidence,
         name="sale-review-download-evidence"),
]
