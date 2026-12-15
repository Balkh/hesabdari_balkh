"""Warehouse-scoped Goods in Transit register and physical receiving."""
from uuid import uuid4

from django.db.models import F, Q, Sum
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from accounting.models import Account
from core.catalog_api import BoundedPageQuery, BoundedSearchQuery, bounded_page
from core.draft_documents_api import save_draft_once
from core.draft_inputs import DraftInput
from fiscal_periods.services import PeriodValidationError, lock_open_posting_period
from inventory.transfer_access import WAREHOUSE_VIEW_OPERATION, may_view_warehouse_movements
from security.master_visibility import deny_scope
from security.operation_registry import BINDING_TARGET_WAREHOUSE, OBJECT, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC
from warehouses.models import Warehouse

from .models import GoodsInTransitLot, TransitLotStatus, TransitReceipt
from .services import TransitDestinationChanged, receive_transit


_TARGET = {"binding_kind": OBJECT, "target_kind": BINDING_TARGET_WAREHOUSE,
           "target_source": TARGET_URL_KWARG, "target_kwarg": "pk"}
_PERMISSIONS = [IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation]
_RECEIVE_OPERATION = "inventory.movement.warehouse.transit_receive"


class TransitListQuery(BoundedSearchQuery):
    status = serializers.ChoiceField(choices=(*TransitLotStatus.values, "all"), default=TransitLotStatus.OPEN)


class TransitReceiptInput(DraftInput):
    quantity = serializers.IntegerField(min_value=1, max_value=2**31 - 1)
    receipt_date = serializers.DateField()


class ReceiptBlocked(RuntimeError):
    def __init__(self, code):
        self.code = code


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
    payload = bounded_page(records.order_by("-ownership_date", "-id"), params)
    can_receive = (HasErpOperation.allows_projection_for_operation(request, _RECEIVE_OPERATION)
                   and Warehouse.objects.filter(pk=pk, is_active=True).exists())
    for record in payload["results"]:
        if can_receive and record["status"] == TransitLotStatus.OPEN:
            record["can_receive"] = True
    return Response({"warehouse_id": pk, **payload})


@erp_operations(
    GET=OperationSpec(operation_id="inventory.movement.warehouse.transit_receipts", permission_key="inventory.movement.view", **_TARGET),
    POST=OperationSpec(operation_id=_RECEIVE_OPERATION, permission_key="inventory.movement.create", **_TARGET),
)
@api_view(["GET", "HEAD", "POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes(_PERMISSIONS)
def warehouse_transit_receipts(request, pk, lot_id):
    lots = GoodsInTransitLot.objects.filter(pk=lot_id, destination_warehouse_id=pk)
    if request.method == "POST":
        return _post_receipt(request, pk, lot_id, lots)

    _require_destination_view(request)
    query = BoundedPageQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    if not lots.exists():
        deny_scope(request, "WAREHOUSE_TRANSIT_LOT_SCOPE_REQUIRED")
    records = TransitReceipt.objects.filter(lot__in=lots, warehouse_id=pk).order_by("-receipt_date", "-id").values(
        "id", "receipt_date", "quantity", "company_quantity", "customer_custody_quantity",
    )
    return Response({"warehouse_id": pk, "lot_id": lot_id, **bounded_page(records, query.validated_data)})


def _post_receipt(request, warehouse_id, lot_id, lots):
    if not may_view_warehouse_movements(request, warehouse_id):
        deny_scope(request, "WAREHOUSE_TRANSIT_RECEIVING_SCOPE_REQUIRED")

    def authorize(_values):
        if not lots.exists():
            deny_scope(request, "WAREHOUSE_TRANSIT_LOT_SCOPE_REQUIRED")

    def receive(values):
        try:
            lock_open_posting_period(values["receipt_date"])
            return receive_transit(
                lot=lot_id, expected_warehouse_id=warehouse_id, user=request.user,
                idempotency_key=uuid4().hex, **values,
            )
        except PeriodValidationError as exc:
            raise ReceiptBlocked("transit_receipt_period") from exc
        except (ValueError, Account.DoesNotExist) as exc:
            raise ReceiptBlocked("transit_receipt_unavailable") from exc

    try:
        return save_draft_once(
            request, TransitReceiptInput, receive, operation=_RECEIVE_OPERATION, pk=f"{warehouse_id}:{lot_id}",
            success_status=status.HTTP_201_CREATED, authorize=authorize,
            response_fields=lambda receipt: {
                "quantity": receipt.quantity, "company_quantity": receipt.company_quantity,
                "customer_custody_quantity": receipt.customer_custody_quantity,
            },
        )
    except (TransitDestinationChanged, GoodsInTransitLot.DoesNotExist):
        deny_scope(request, "WAREHOUSE_TRANSIT_LOT_SCOPE_REQUIRED")
    except ReceiptBlocked as exc:
        return Response({"error": {"code": exc.code}}, status=status.HTTP_409_CONFLICT)
