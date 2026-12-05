from django.urls import path
from core.catalog_api import identity_views
from sales.warehouse_check_views import LIST_OPERATION
from security.master_visibility import keeper_limited
from security.operation_registry import BINDING_TARGET_WAREHOUSE
from security.permissions import HasErpOperation
from .models import Warehouse
from .services import WarehouseValidationError, create_warehouse, update_warehouse, set_warehouse_active


def check_capability(request, warehouse):
    if (warehouse.is_active and keeper_limited(request.user)
            and HasErpOperation.allows_projection_for_operation(request, LIST_OPERATION)):
        return {"can_issue_sale_checks": True}
    return {}


collection, detail, active = identity_views(
    domain="warehouses", resource="warehouse", target_kind=BINDING_TARGET_WAREHOUSE,
    model=Warehouse, create=create_warehouse, update=update_warehouse,
    set_active=set_warehouse_active, validation_error=WarehouseValidationError,
    warehouse_scoped=True, detail_projection=check_capability,
)

urlpatterns = [
    path("", collection, name="warehouse-collection"),
    path("<int:pk>/", detail, name="warehouse-detail"),
    path("<int:pk>/active/", active, name="warehouse-active"),
]
