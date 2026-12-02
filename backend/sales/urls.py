from django.urls import path

from core.draft_documents_api import draft_document_views
from security.operation_registry import BINDING_TARGET_SALE

from .models import Sale, SaleStatus

draft_collection, draft_detail = draft_document_views(
    domain="sales", model=Sale, draft_status=SaleStatus.DRAFT,
    target_kind=BINDING_TARGET_SALE, date_field="sale_date",
    detail_fields=("sale_type", "channel", "payment_mode"),
)

urlpatterns = [
    path("drafts/", draft_collection, name="sale-draft-collection"),
    path("drafts/<int:pk>/", draft_detail, name="sale-draft-detail"),
]
