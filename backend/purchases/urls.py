from django.urls import path

from core.draft_documents_api import draft_document_views
from security.operation_registry import BINDING_TARGET_PURCHASE

from . import landed_cost_views
from .draft_inputs import PurchaseDraftInput, PurchaseDraftPatch, edit_purchase_draft
from .models import Purchase, PurchaseStatus
from .services import create_purchase

draft_collection, draft_detail = draft_document_views(
    domain="purchases", model=Purchase, draft_status=PurchaseStatus.DRAFT,
    target_kind=BINDING_TARGET_PURCHASE, date_field="purchase_date",
    detail_fields=("delivery_mode",), create=create_purchase, create_input=PurchaseDraftInput,
    update=edit_purchase_draft, update_input=PurchaseDraftPatch,
)

urlpatterns = [
    path("drafts/", draft_collection, name="purchase-draft-collection"),
    path("drafts/<int:pk>/", draft_detail, name="purchase-draft-detail"),
    path("landed-costs/", landed_cost_views.landed_cost_collection, name="landed-cost-collection"),
    path("landed-costs/<int:pk>/", landed_cost_views.landed_cost_detail, name="landed-cost-detail"),
    path("landed-costs/<int:pk>/post/", landed_cost_views.landed_cost_post, name="landed-cost-post"),
    path("landed-costs/<int:pk>/reverse/", landed_cost_views.landed_cost_reverse, name="landed-cost-reverse"),
]
