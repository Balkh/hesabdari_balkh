"""Check source and destination authorization against established warehouse policy."""
from security.authorization import AuthContext, TargetReference, resolve_operation
from security.master_visibility import assigned_warehouse_rows
from security.operation_registry import BINDING_TARGET_WAREHOUSE, OPERATION_SPECS
from warehouses.models import Warehouse


TRANSFER_CREATE_OPERATION = "inventory.movement.warehouse.transfer"
WAREHOUSE_VIEW_OPERATION = "warehouses.warehouse.object.retrieve"
MOVEMENTS_LIST_OPERATION = "inventory.movement.warehouse.history"


def may_transfer_between(request, source_id, destination_id):
    return _allows_warehouse_operations(request, (
        (WAREHOUSE_VIEW_OPERATION, source_id),
        (WAREHOUSE_VIEW_OPERATION, destination_id),
        (TRANSFER_CREATE_OPERATION, destination_id),
    ))


def may_view_warehouse_movements(request, warehouse_id):
    return _allows_warehouse_operations(request, (
        (WAREHOUSE_VIEW_OPERATION, warehouse_id),
        (MOVEMENTS_LIST_OPERATION, warehouse_id),
    ))


def _allows_warehouse_operations(request, checks):
    context = AuthContext.from_request(request)
    return all(resolve_operation(
        request.user, OPERATION_SPECS[operation], auth_context=context,
        target_reference=TargetReference(target_kind=BINDING_TARGET_WAREHOUSE, pk=warehouse_id),
    ).allowed for operation, warehouse_id in checks)


def transfer_destinations(request, source_id):
    return warehouses_in_movement_scope(request, Warehouse.objects.filter(is_active=True).exclude(pk=source_id))


def warehouses_in_movement_scope(request, warehouses):
    raw = getattr(request, "_request", request)
    context = getattr(raw, "_erp_authorization_audit_context", {})
    if context.get("decision_source") != "GM":
        return assigned_warehouse_rows(warehouses, request.user)
    return warehouses
