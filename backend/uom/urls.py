from django.urls import path

from core.catalog_api import identity_views
from security.operation_registry import BINDING_TARGET_UOM
from .models import UnitOfMeasure
from .services import UOMValidationError, create_uom, update_uom, set_uom_active

collection, detail, active = identity_views(
    resource="uom", target_kind=BINDING_TARGET_UOM, model=UnitOfMeasure,
    create=create_uom, update=update_uom, set_active=set_uom_active,
    validation_error=UOMValidationError,
)

urlpatterns = [
    path("", collection, name="uom-collection"),
    path("<int:pk>/", detail, name="uom-detail"),
    path("<int:pk>/active/", active, name="uom-active"),
]
