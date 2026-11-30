from django.urls import path
from core.catalog_api import identity_views
from security.operation_registry import BINDING_TARGET_WAREHOUSE
from .models import Warehouse
from .services import WarehouseValidationError, create_warehouse, update_warehouse, set_warehouse_active

collection, detail, active = identity_views(
    domain="warehouses", resource="warehouse", target_kind=BINDING_TARGET_WAREHOUSE,
    model=Warehouse, create=create_warehouse, update=update_warehouse,
    set_active=set_warehouse_active, validation_error=WarehouseValidationError,
    warehouse_scoped=True,
)

urlpatterns = [
    path("", collection, name="warehouse-collection"),
    path("<int:pk>/", detail, name="warehouse-detail"),
    path("<int:pk>/active/", active, name="warehouse-active"),
]
