from django.urls import path

from core.catalog_api import identity_views
from security.operation_registry import BINDING_TARGET_CATEGORY
from .models import Category
from .services import CategoryValidationError, create_category, update_category, set_category_active

collection, detail, active = identity_views(
    resource="category", target_kind=BINDING_TARGET_CATEGORY, model=Category,
    create=create_category, update=update_category, set_active=set_category_active,
    validation_error=CategoryValidationError,
)

urlpatterns = [
    path("", collection, name="category-collection"),
    path("<int:pk>/", detail, name="category-detail"),
    path("<int:pk>/active/", active, name="category-active"),
]
