from django.urls import path
from core.catalog_api import identity_views
from goods_in_transit.warehouse_views import warehouse_transit_lots, warehouse_transit_receipts
from inventory.stock_views import STOCK_LIST_OPERATION, warehouse_movements, warehouse_stock, warehouse_transfer_detail
from inventory.transfer_views import warehouse_transfers
from sales.warehouse_check_views import HANDOVER_LIST_OPERATION, LIST_OPERATION
from security.master_visibility import keeper_limited
from security.operation_registry import BINDING_TARGET_WAREHOUSE
from security.permissions import HasErpOperation, IsGMWithVerifiedMFA
from .models import Warehouse
from .services import WarehouseValidationError, create_warehouse, update_warehouse, set_warehouse_active


def check_capability(request, warehouse):
    capabilities = {}
    if HasErpOperation.allows_projection_for_operation(request, STOCK_LIST_OPERATION):
        capabilities["can_view_stock"] = True
    if (warehouse.is_active and keeper_limited(request.user)
            and HasErpOperation.allows_projection_for_operation(request, LIST_OPERATION)):
        capabilities["can_issue_sale_checks"] = True
    elif (IsGMWithVerifiedMFA().has_permission(request, None)
            and HasErpOperation.allows_projection_for_operation(request, HANDOVER_LIST_OPERATION)):
        capabilities["can_confirm_sale_handovers"] = True
    return capabilities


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
    path("<int:pk>/stock/", warehouse_stock, name="warehouse-stock"),
    path("<int:pk>/transit/", warehouse_transit_lots, name="warehouse-transit-lots"),
    path("<int:pk>/transit/<int:lot_id>/receipts/", warehouse_transit_receipts, name="warehouse-transit-receipts"),
    path("<int:pk>/stock/transfers/", warehouse_transfers, name="warehouse-transfers"),
    path("<int:pk>/stock/<int:product_id>/movements/", warehouse_movements, name="warehouse-stock-movements"),
    path("<int:pk>/stock/<int:product_id>/movements/<int:movement_id>/transfer/",
         warehouse_transfer_detail, name="warehouse-transfer-detail"),
]
