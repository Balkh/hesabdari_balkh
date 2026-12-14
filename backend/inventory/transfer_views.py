"""Post an ordinary transfer through the canonical inventory service."""
from django.db.models import Q
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.catalog_api import BoundedSearchQuery
from core.draft_documents_api import save_draft_once
from core.draft_inputs import DraftInput
from fiscal_periods.services import PeriodValidationError, lock_open_posting_period
from security.master_visibility import deny_scope
from security.operation_registry import BINDING_TARGET_WAREHOUSE, OBJECT, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC
from warehouses.models import Warehouse

from .models import StockMovement
from .services import transfer_stock
from .transfer_access import (
    TRANSFER_CREATE_OPERATION, WAREHOUSE_VIEW_OPERATION, may_transfer_between, transfer_destinations,
)


TRANSFER_DESTINATIONS_OPERATION = "inventory.movement.warehouse.transfer_destinations"
_TARGET = {"binding_kind": OBJECT, "target_kind": BINDING_TARGET_WAREHOUSE,
           "target_source": TARGET_URL_KWARG, "target_kwarg": "pk"}
_TRANSFER_PERMISSION = "inventory.movement.create"


class TransferInput(DraftInput):
    product_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    destination_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    quantity = serializers.IntegerField(min_value=1, max_value=2**31 - 1)
    movement_date = serializers.DateField()
    reference = serializers.CharField(max_length=80)
    reason = serializers.CharField(max_length=500)


class TransferBlocked(RuntimeError):
    def __init__(self, code):
        self.code = code


@erp_operations(
    GET=OperationSpec(operation_id=TRANSFER_DESTINATIONS_OPERATION, permission_key=_TRANSFER_PERMISSION, **_TARGET),
    POST=OperationSpec(operation_id=TRANSFER_CREATE_OPERATION, permission_key=_TRANSFER_PERMISSION, **_TARGET),
)
@api_view(["GET", "HEAD", "POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def warehouse_transfers(request, pk):
    if request.method in {"GET", "HEAD"}:
        if (not HasErpOperation.allows_projection_for_operation(request, WAREHOUSE_VIEW_OPERATION)
                or not Warehouse.objects.filter(pk=pk, is_active=True).exists()):
            deny_scope(request, "WAREHOUSE_TRANSFER_SCOPE_REQUIRED")
        query = BoundedSearchQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        rows = transfer_destinations(request, pk)
        if params["q"]:
            rows = rows.filter(Q(name__icontains=params["q"]) | Q(name_fa__icontains=params["q"]))
        page, size = params["page"], params["page_size"]
        start = (page - 1) * size
        results = rows.order_by("name", "pk").values("id", "name", "name_fa")[start:start + size]
        return Response({"warehouse_id": pk, "page": page, "page_size": size, "count": rows.count(), "results": list(results)})

    def authorize(values):
        destination_id = values["destination_id"]
        if not may_transfer_between(request, pk, destination_id):
            deny_scope(request, "WAREHOUSE_TRANSFER_SCOPE_REQUIRED")
        if destination_id == pk:
            raise ValidationError({"destination_id": ["Select a different warehouse."]})

    def execute(values):
        if not StockMovement.objects.filter(warehouse_id=pk, product_id=values["product_id"]).exists():
            raise TransferBlocked("warehouse_transfer_unavailable")
        try:
            lock_open_posting_period(values["movement_date"])
            outgoing, _ = transfer_stock(
                product=values["product_id"], source_warehouse=pk, destination_warehouse=values["destination_id"],
                quantity=values["quantity"], movement_date=values["movement_date"], reference=values["reference"],
                description=values["reason"], user=request.user,
            )
        except PeriodValidationError as exc:
            raise TransferBlocked("warehouse_transfer_period") from exc
        except ValueError as exc:
            raise TransferBlocked("warehouse_transfer_unavailable") from exc
        return outgoing

    try:
        return save_draft_once(
            request, TransferInput, execute, operation=TRANSFER_CREATE_OPERATION, success_status=status.HTTP_201_CREATED,
            pk=pk, authorize=authorize, response_fields=lambda movement: {"reference": movement.reference},
        )
    except TransferBlocked as exc:
        return Response({"error": {"code": exc.code}}, status=status.HTTP_409_CONFLICT)
