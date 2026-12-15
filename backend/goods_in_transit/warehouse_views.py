"""Warehouse-scoped quantities from posted Goods in Transit lots and receipts."""
from django.db.models import F, Q, Sum
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.response import Response

from core.catalog_api import BoundedPageQuery, BoundedSearchQuery, bounded_page
from inventory.transfer_access import WAREHOUSE_VIEW_OPERATION
from security.master_visibility import deny_scope
from security.operation_registry import BINDING_TARGET_WAREHOUSE, OBJECT, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC

from .models import GoodsInTransitLot, TransitLotStatus, TransitReceipt


_TARGET = {"binding_kind": OBJECT, "target_kind": BINDING_TARGET_WAREHOUSE,
           "target_source": TARGET_URL_KWARG, "target_kwarg": "pk"}
_PERMISSIONS = [IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation]


class TransitListQuery(BoundedSearchQuery):
    status = serializers.ChoiceField(choices=(*TransitLotStatus.values, "all"), default=TransitLotStatus.OPEN)


def _require_destination_view(request):
    if not HasErpOperation.allows_projection_for_operation(request, WAREHOUSE_VIEW_OPERATION):
        deny_scope(request, "WAREHOUSE_TRANSIT_SCOPE_REQUIRED")


@erp_operations(GET=OperationSpec(operation_id="inventory.movement.warehouse.transit_lots",
                                  permission_key="inventory.movement.view", **_TARGET))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes(_PERMISSIONS)
def warehouse_transit_lots(request, pk):
    _require_destination_view(request)
    query = TransitListQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    params = query.validated_data
    rows = GoodsInTransitLot.objects.filter(destination_warehouse_id=pk)
    if params["status"] != "all":
        rows = rows.filter(status=params["status"])
    if params["q"]:
        search = params["q"]
        rows = rows.filter(Q(product__code__icontains=search) | Q(product__name__icontains=search)
                           | Q(product__name_fa__icontains=search))
    records = rows.values(
        "id", "ownership_date", "status", "original_quantity", "remaining_quantity",
        code=F("product__code"), name=F("product__name"), name_fa=F("product__name_fa"),
        unit=F("product__primary_uom__name"), unit_fa=F("product__primary_uom__name_fa"),
    ).annotate(received_here=Sum("receipts__quantity", filter=Q(receipts__warehouse_id=pk), default=0))
    return Response({"warehouse_id": pk, **bounded_page(records.order_by("-ownership_date", "-id"), params)})


@erp_operations(GET=OperationSpec(operation_id="inventory.movement.warehouse.transit_receipts",
                                  permission_key="inventory.movement.view", **_TARGET))
@api_view(["GET", "HEAD"])
@authentication_classes([SessionAuthentication])
@permission_classes(_PERMISSIONS)
def warehouse_transit_receipts(request, pk, lot_id):
    _require_destination_view(request)
    query = BoundedPageQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    lots = GoodsInTransitLot.objects.filter(pk=lot_id, destination_warehouse_id=pk)
    if not lots.exists():
        deny_scope(request, "WAREHOUSE_TRANSIT_LOT_SCOPE_REQUIRED")
    records = TransitReceipt.objects.filter(lot__in=lots, warehouse_id=pk).order_by("-receipt_date", "-id").values(
        "id", "receipt_date", "quantity", "company_quantity", "customer_custody_quantity",
    )
    return Response({"warehouse_id": pk, "lot_id": lot_id, **bounded_page(records, query.validated_data)})
