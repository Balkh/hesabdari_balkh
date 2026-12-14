"""Quantity-only reads of posted stock for the authorized warehouse."""
from django.db.models import F, Q, Sum
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.response import Response

from core.catalog_api import BoundedPageQuery, BoundedSearchQuery
from security.master_visibility import deny_scope
from security.operation_registry import BINDING_TARGET_WAREHOUSE, OBJECT, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC
from warehouses.models import Warehouse

from .models import MovementType, StockMovement
from .stock import movements_for
from .transfer_access import (
    MOVEMENTS_LIST_OPERATION, TRANSFER_CREATE_OPERATION, WAREHOUSE_VIEW_OPERATION,
    may_view_warehouse_movements, transfer_destinations, warehouses_in_movement_scope,
)
from .transfer_history import TRANSFER_TYPES, posted_transfer_pairs


STOCK_LIST_OPERATION = "inventory.movement.warehouse.stock"
TRANSFER_DETAIL_OPERATION = "inventory.movement.warehouse.transfer_detail"
_TARGET = {"binding_kind": OBJECT, "target_kind": BINDING_TARGET_WAREHOUSE,
           "target_source": TARGET_URL_KWARG, "target_kwarg": "pk"}
_PERMISSIONS = [IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation]


class WarehouseStockQuery(BoundedSearchQuery):
    balance = serializers.ChoiceField(choices=("all", "nonzero"), default="all")


class WarehouseMovementQuery(BoundedPageQuery):
    date_from = serializers.DateField(input_formats=["%Y-%m-%d"], required=False)
    date_to = serializers.DateField(input_formats=["%Y-%m-%d"], required=False)
    movement_type = serializers.ChoiceField(choices=MovementType.values, required=False)

    def validate(self, attrs):
        start, end = attrs.get("date_from"), attrs.get("date_to")
        if start is not None and end is not None and start > end:
            raise serializers.ValidationError({"date_to": ["The end date must be on or after the start date."]})
        return attrs


def _require_warehouse_view(request):
    if not HasErpOperation.allows_projection_for_operation(request, WAREHOUSE_VIEW_OPERATION):
        deny_scope(request, "WAREHOUSE_STOCK_SCOPE_REQUIRED")


def _page(rows, params):
    page, size = params["page"], params["page_size"]
    start = (page - 1) * size
    return {"page": page, "page_size": size, "count": rows.count(), "results": list(rows[start:start + size])}


@erp_operations(GET=OperationSpec(operation_id=STOCK_LIST_OPERATION, permission_key="inventory.movement.view", **_TARGET))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes(_PERMISSIONS)
def warehouse_stock(request, pk):
    _require_warehouse_view(request)
    query = WarehouseStockQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    params = query.validated_data
    movements = StockMovement.objects.filter(warehouse_id=pk)
    search = params["q"]
    if search:
        movements = movements.filter(
            Q(product__code__icontains=search) | Q(product__name__icontains=search) | Q(product__name_fa__icontains=search)
        )
    products = movements.values(
        "product_id", code=F("product__code"), name=F("product__name"), name_fa=F("product__name_fa"),
        unit=F("product__primary_uom__name"), unit_fa=F("product__primary_uom__name_fa"),
        product_active=F("product__is_active"),
    ).annotate(on_hand=Sum("quantity")).order_by("code", "product_id")
    if params["balance"] == "nonzero":
        products = products.exclude(on_hand=0)
    payload = _page(products, params)
    may_transfer = (HasErpOperation.allows_projection_for_operation(request, TRANSFER_CREATE_OPERATION)
                    and Warehouse.objects.filter(pk=pk, is_active=True).exists()
                    and transfer_destinations(request, pk).exists())
    for row in payload["results"]:
        active = row.pop("product_active")
        row["can_transfer"] = bool(may_transfer and active and row["on_hand"] > 0)
        row["on_hand"] = str(row["on_hand"])
    return Response({"warehouse_id": pk, **payload})


@erp_operations(GET=OperationSpec(operation_id=MOVEMENTS_LIST_OPERATION, permission_key="inventory.movement.view", **_TARGET))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes(_PERMISSIONS)
def warehouse_movements(request, pk, product_id):
    _require_warehouse_view(request)
    query = WarehouseMovementQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    params = query.validated_data
    rows = movements_for(product_id, pk)
    if not rows.exists():
        deny_scope(request, "WAREHOUSE_STOCK_PRODUCT_SCOPE_REQUIRED")
    if "date_from" in params:
        rows = rows.filter(movement_date__gte=params["date_from"])
    if "date_to" in params:
        rows = rows.filter(movement_date__lte=params["date_to"])
    if "movement_type" in params:
        rows = rows.filter(movement_type=params["movement_type"])
    records = rows.order_by("-movement_date", "-id").values(
        "id", "movement_date", "movement_type", "quantity", "journal_entry_id",
    )
    payload = _page(records, params)
    candidates = set()
    for record in payload["results"]:
        journal_id = record.pop("journal_entry_id")
        if journal_id is not None and record["movement_type"] in TRANSFER_TYPES:
            candidates.add(journal_id)
    if candidates:
        pairs = posted_transfer_pairs(candidates)
        counterpart_by_movement = {}
        for outgoing, incoming in pairs.values():
            counterpart_by_movement[outgoing["id"]] = incoming["warehouse_id"]
            counterpart_by_movement[incoming["id"]] = outgoing["warehouse_id"]
        accessible = warehouses_in_movement_scope(
            request, Warehouse.objects.filter(pk__in=set(counterpart_by_movement.values())),
        ).values_list("pk", flat=True)
        accessible = set(accessible)
        for record in payload["results"]:
            if counterpart_by_movement.get(record["id"]) in accessible:
                record["can_view_transfer"] = True
    return Response({"warehouse_id": pk, "product_id": product_id, **payload})


@erp_operations(GET=OperationSpec(operation_id=TRANSFER_DETAIL_OPERATION, permission_key="inventory.movement.view", **_TARGET))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes(_PERMISSIONS)
def warehouse_transfer_detail(request, pk, product_id, movement_id):
    _require_warehouse_view(request)
    journal_id = StockMovement.objects.filter(
        pk=movement_id, product_id=product_id, warehouse_id=pk, movement_type__in=TRANSFER_TYPES,
    ).values_list("journal_entry_id", flat=True).first()
    pair = posted_transfer_pairs({journal_id}).get(journal_id) if journal_id is not None else None
    if not pair or movement_id not in (pair[0]["id"], pair[1]["id"]):
        deny_scope(request, "WAREHOUSE_TRANSFER_DETAIL_SCOPE_REQUIRED")
    outgoing, incoming = pair
    source_id, destination_id = outgoing["warehouse_id"], incoming["warehouse_id"]
    counterpart_id = destination_id if source_id == pk else source_id
    if not may_view_warehouse_movements(request, counterpart_id):
        deny_scope(request, "WAREHOUSE_TRANSFER_DETAIL_SCOPE_REQUIRED")

    warehouses = {row["id"]: row for row in Warehouse.objects.filter(
        pk__in=(source_id, destination_id),
    ).values("id", "name", "name_fa")}
    return Response({
        "movement_id": movement_id, "product_id": product_id,
        "source": warehouses[source_id], "destination": warehouses[destination_id],
        "movement_date": outgoing["movement_date"], "quantity": incoming["quantity"],
        "reference": outgoing["reference"], "reason": outgoing["description"],
    })
