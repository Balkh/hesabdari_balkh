from django.db.models import F, Q
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from core.catalog_api import BoundedSearchQuery
from core.draft_documents_api import save_draft_once
from core.draft_inputs import DraftInput
from security.master_visibility import deny_scope, keeper_limited
from security.operation_registry import BINDING_TARGET_WAREHOUSE, OBJECT, OperationSpec, TARGET_URL_KWARG, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, IsGMWithVerifiedMFA, RequireStrictRBAC

from .warehouse_checks import (
    WarehouseCheckConflict, confirm_warehouse_check_handover, issue_sale_warehouse_check,
    issueable_allocations, issued_warehouse_checks, with_checked_quantity,
)


ISSUE_PERMISSION = "sales.warehousecheck.issue"
LIST_OPERATION = "sales.warehousecheck.allocations.list"
ISSUE_OPERATION = "sales.warehousecheck.object.issue"
HANDOVER_PERMISSION = "sales.warehousecheck.confirm_handover"
HANDOVER_LIST_OPERATION = "sales.warehousecheck.handovers.list"
HANDOVER_OPERATION = "sales.warehousecheck.object.confirm_handover"
WAREHOUSE_TARGET = {"binding_kind": OBJECT, "target_kind": BINDING_TARGET_WAREHOUSE,
                    "target_source": TARGET_URL_KWARG, "target_kwarg": "pk"}


class WarehouseCheckInput(DraftInput):
    allocation_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    quantity = serializers.IntegerField(min_value=1, max_value=2**31 - 1)


class WarehouseHandoverInput(DraftInput):
    check_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    confirmed = serializers.BooleanField(required=True)

    def validate_confirmed(self, value):
        if value is not True:
            raise serializers.ValidationError("Confirm physical delivery of the check quantity.")
        return value


@erp_operations(
    GET=OperationSpec(operation_id=LIST_OPERATION, permission_key=ISSUE_PERMISSION, **WAREHOUSE_TARGET),
    POST=OperationSpec(operation_id=ISSUE_OPERATION, permission_key=ISSUE_PERMISSION, **WAREHOUSE_TARGET),
)
@api_view(["GET", "HEAD", "POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def warehouse_checks(request, pk):
    if not keeper_limited(request.user):
        deny_scope(request, "WAREHOUSE_CHECK_REQUIRES_KEEPER")
    if request.method == "POST":
        try:
            return save_draft_once(
                request, WarehouseCheckInput,
                lambda values: issue_sale_warehouse_check(warehouse_id=pk, actor=request.user, **values),
                operation=ISSUE_OPERATION, pk=pk, success_status=status.HTTP_201_CREATED,
                response_fields=lambda check: {"number": check.number, "quantity": check.quantity,
                                               "issued_at": check.finalized_at.isoformat()},
            )
        except WarehouseCheckConflict as exc:
            return Response({"error": {"code": "warehouse_check_conflict", "message": str(exc)}},
                            status=status.HTTP_409_CONFLICT)

    query = BoundedSearchQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    params = query.validated_data
    rows = issueable_allocations(pk)
    if params["q"]:
        rows = rows.filter(sale_line__sale__document_number__icontains=params["q"])
    rows = with_checked_quantity(rows).filter(quantity__gt=F("checked_quantity"))
    page, size = params["page"], params["page_size"]
    offset = (page - 1) * size
    results = rows.order_by("-sale_line__sale__finalized_at", "id").values(
        "id", "quantity", "checked_quantity", document_number=F("sale_line__sale__document_number"),
        product_code=F("sale_line__product__code"), product_name=F("sale_line__product__name"),
        product_name_fa=F("sale_line__product__name_fa"),
    )[offset:offset + size]
    return Response({"count": rows.count(), "page": page, "page_size": size, "results": list(results)})


@erp_operations(
    GET=OperationSpec(operation_id=HANDOVER_LIST_OPERATION, permission_key=HANDOVER_PERMISSION, **WAREHOUSE_TARGET),
    POST=OperationSpec(operation_id=HANDOVER_OPERATION, permission_key=HANDOVER_PERMISSION, **WAREHOUSE_TARGET),
)
@api_view(["GET", "HEAD", "POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def warehouse_handovers(request, pk):
    if not IsGMWithVerifiedMFA().has_permission(request, None):
        deny_scope(request, "WAREHOUSE_HANDOVER_REQUIRES_VERIFIED_GM")
    if request.method == "POST":
        try:
            return save_draft_once(
                request, WarehouseHandoverInput,
                lambda values: confirm_warehouse_check_handover(warehouse_id=pk, actor=request.user, check_id=values["check_id"]),
                operation=HANDOVER_OPERATION, pk=pk, success_status=status.HTTP_200_OK,
                response_fields=lambda handover: {"confirmed_at": handover.confirmed_at.isoformat()},
            )
        except WarehouseCheckConflict as exc:
            return Response({"error": {"code": "warehouse_handover_conflict", "message": str(exc)}},
                            status=status.HTTP_409_CONFLICT)

    query = BoundedSearchQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    params = query.validated_data
    rows = issued_warehouse_checks(pk).filter(handover__isnull=True, reversal__isnull=True)
    if params["q"]:
        rows = rows.filter(Q(number__icontains=params["q"]) | Q(sale__document_number__icontains=params["q"]))
    page, size = params["page"], params["page_size"]
    offset = (page - 1) * size
    results = rows.order_by("-finalized_at", "id").values(
        "id", "number", "quantity", document_number=F("sale__document_number"),
        product_code=F("sale_line__product__code"), product_name=F("sale_line__product__name"),
        product_name_fa=F("sale_line__product__name_fa"),
    )[offset:offset + size]
    return Response({"count": rows.count(), "page": page, "page_size": size, "results": list(results)})
