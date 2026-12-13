"""Session-protected actual returns from a financially posted ordinary purchase."""
import hashlib
import re
from decimal import Decimal

from django.db.models import Exists, OuterRef, Q, Subquery, Sum
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from accounting.models import Account, JournalEntry
from accounting.services import JournalValidationError
from core.catalog_api import BoundedPageQuery
from core.draft_inputs import DraftInput
from core.idempotency import DuplicateOperationError
from core.models import IdempotencyRecord
from currencies.models import Currency
from fiscal_periods.services import PeriodValidationError
from inventory.models import MovementType, StockMovement
from inventory.services import InventoryValidationError, returned_units_by_source
from party_ledger.services import PartyLedgerValidationError
from security.master_visibility import deny_scope
from security.operation_registry import OperationSpec, erp_operations
from security.permissions import HasErpOperation, IsAuthenticatedForERP, RequireStrictRBAC

from .models import Purchase, PurchaseDeliveryMode, PurchaseReturnStatus, PurchaseStatus, SupplierRefund, SupplierRefundStatus
from .posting import workflow_posting_exists
from .review import VIEW_PERMISSION, can_view_purchase
from .review_views import POSTED_JOURNAL_PROJECTION, PURCHASE_TARGET
from .services import (
    PURCHASE_RETURN_POST_OPERATION, PURCHASE_RETURN_REVERSE_OPERATION, PurchaseReturnRefunded,
    PurchaseValidationError, post_purchase_return, reverse_purchase_return,
)
from .supplier_refund_services import (
    SupplierRefundValidationError, create_supplier_refund, remaining_supplier_claim, reverse_supplier_refund,
)


RETURN_PERMISSION = "purchases.document.reverse"
RETURN_ACCESS_DENIED = "PURCHASE_RETURN_ACCESS_REQUIRED"
REVERSE_OPERATION = "purchases.document.return.reverse"
REFUND_VIEW_OPERATION = "purchases.document.return.refund.list"
REFUND_CREATE_OPERATION = "purchases.document.return.refund.create"
REFUND_REVERSE_OPERATION = "purchases.document.return.refund.reverse"


class PurchaseReturnInput(DraftInput):
    source_movement_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    quantity = serializers.IntegerField(min_value=1, max_value=2**31 - 1)
    return_date = serializers.DateField()
    reason = serializers.CharField(max_length=500)


class PurchaseReturnReversalInput(DraftInput):
    reason = serializers.CharField(max_length=500)


class SupplierRefundInput(DraftInput):
    refund_date = serializers.DateField()
    refund_currency = serializers.CharField(min_length=3, max_length=3, trim_whitespace=False)
    claim_amount = serializers.DecimalField(max_digits=20, decimal_places=2, min_value=Decimal("0.01"))
    rate = serializers.DecimalField(max_digits=16, decimal_places=4, min_value=Decimal("0.0001"), required=False)
    reason = serializers.CharField(max_length=500)


def _source_movements(purchase):
    lines = dict(purchase.lines.values_list("id", "product_id"))
    products = {f"{purchase.document_number}:LINE:{pk}": product for pk, product in lines.items()}
    movements = StockMovement.objects.filter(
        movement_type=MovementType.PURCHASE_RECEIPT, reference__in=products,
        source_party_id=purchase.supplier_id, warehouse_id=purchase.warehouse_id,
        currency_id=purchase.currency_id, quantity__gt=0,
    ).select_related("product").order_by("pk")
    return [movement for movement in movements if products[movement.reference] == movement.product_id]


def _eligible_sources(purchase):
    movements = _source_movements(purchase)
    returned = returned_units_by_source([movement.pk for movement in movements])
    stock_rows = StockMovement.objects.filter(
        warehouse_id=purchase.warehouse_id, product_id__in={movement.product_id for movement in movements},
    ).order_by().values("product_id").annotate(total=Sum("quantity"))
    stock = {row["product_id"]: row["total"] for row in stock_rows}
    return [{
        "id": movement.pk, "reference": movement.reference,
        "product_code": movement.product.code, "product_name": movement.product.name,
        "product_name_fa": movement.product.name_fa, "received_quantity": movement.quantity,
        "remaining_quantity": max(0, movement.quantity - returned.get(movement.pk, 0)),
        "warehouse_quantity": max(0, stock.get(movement.product_id, 0)),
    } for movement in movements]


def _history(request, purchase, *, page, size):
    may_view_journal = HasErpOperation.allows_object_projection(request, POSTED_JOURNAL_PROJECTION)
    may_reverse = HasErpOperation.allows_projection_for_operation(request, REVERSE_OPERATION)
    may_view_refunds = HasErpOperation.allows_projection_for_operation(request, REFUND_VIEW_OPERATION)
    may_create_refund = may_view_refunds and HasErpOperation.allows_projection_for_operation(request, REFUND_CREATE_OPERATION)
    active_refunds = SupplierRefund.objects.filter(purchase_return_id=OuterRef("pk"), status=SupplierRefundStatus.POSTED)
    rows = purchase.purchase_returns.select_related(
        "inventory_return__product", "journal_entry", "reversal__created_by", "reversal__journal_entry",
    ).filter(inventory_return__isnull=False).annotate(has_refund=Exists(active_refunds)).order_by("-posted_at", "-pk")
    if may_view_refunds:
        rows = rows.annotate(has_refund_history=Exists(SupplierRefund.objects.filter(purchase_return_id=OuterRef("pk"))))
    start = (page - 1) * size
    results = []
    for row in rows[start:start + size]:
        product = row.inventory_return.product
        item = {
            "id": row.pk, "document_number": row.document_number, "status": row.status,
            "return_date": row.return_date, "quantity": row.quantity, "amount": str(row.amount),
            "reason": row.reason, "product_code": product.code,
            "product_name": product.name, "product_name_fa": product.name_fa,
            "source_reference": row.inventory_return.source_document,
            "can_reverse": may_reverse and row.status == PurchaseReturnStatus.POSTED and not row.has_refund,
            "refund_blocks_reversal": may_reverse and row.status == PurchaseReturnStatus.POSTED and row.has_refund,
            "can_view_refunds": may_view_refunds and (
                row.has_refund_history or (may_create_refund and row.status == PurchaseReturnStatus.POSTED)
            ),
        }
        if may_view_journal:
            item["journal_number"] = row.journal_entry.number
        reversal = getattr(row, "reversal", None)
        if reversal is not None:
            data = {"reason": reversal.reason, "reversed_at": reversal.reversed_at,
                    "reversed_by": reversal.created_by.get_username() if reversal.created_by else None}
            if may_view_journal:
                data["journal_number"] = reversal.journal_entry.number
            item["reversal"] = data
        results.append(item)
    return {"count": rows.count(), "page": page, "page_size": size, "results": results}


def _operation_key(request, prefix, *target_ids):
    token = request.headers.get("Idempotency-Key", "")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,96}", token):
        raise ValidationError({"idempotency_key": ["A valid Idempotency-Key header is required."]})
    identity = ":".join([str(request.user.pk), *map(str, target_ids), token])
    return prefix + ":" + hashlib.sha256(identity.encode()).hexdigest()


def _apply_return(service, *, key, operation, success_status):
    try:
        result = service()
    except PeriodValidationError as exc:
        return Response({"error": {"code": "purchase_return_period", "message": str(exc)}}, status=status.HTTP_409_CONFLICT)
    except DuplicateOperationError as exc:
        if IdempotencyRecord.objects.filter(key=key, operation=operation).exists():
            return Response({"error": {"code": "draft_conflict", "message": str(exc)}}, status=status.HTTP_409_CONFLICT)
        raise exc.__cause__ or exc
    except PurchaseReturnRefunded as exc:
        return Response({"error": {"code": "purchase_return_refunded", "message": str(exc)}}, status=status.HTTP_409_CONFLICT)
    except (InventoryValidationError, PurchaseValidationError, JournalValidationError,
            PartyLedgerValidationError, Account.DoesNotExist):
        return Response({"error": {"code": "purchase_return_unavailable",
                                   "message": "Check the return quantity, date and accounting setup."}},
                        status=status.HTTP_409_CONFLICT)
    return Response({"id": result.pk}, status=success_status)


def _post_return(request, purchase):
    key = _operation_key(request, "purchase-return", purchase.pk)
    payload = PurchaseReturnInput(data=request.data)
    payload.is_valid(raise_exception=True)
    values = payload.validated_data
    source = next((movement for movement in _source_movements(purchase) if movement.pk == values["source_movement_id"]), None)
    if source is None:
        raise ValidationError({"source_movement_id": ["Select a receipt from this purchase."]})
    return _apply_return(
        lambda: post_purchase_return(
            purchase=purchase, product=source.product_id, source_movement=source,
            quantity=values["quantity"], return_date=values["return_date"], reason=values["reason"],
            user=request.user, idempotency_key=key, require_open_period=True,
        ),
        key=key, operation=PURCHASE_RETURN_POST_OPERATION, success_status=status.HTTP_201_CREATED,
    )


def _posted_purchase(request, pk):
    if not can_view_purchase(request.user):
        deny_scope(request, RETURN_ACCESS_DENIED)
    purchase = Purchase.objects.filter(
        workflow_posting_exists(), pk=pk, status=PurchaseStatus.POSTED, posted_at__isnull=False,
        delivery_mode=PurchaseDeliveryMode.IMMEDIATE,
    ).first()
    if purchase is None:
        deny_scope(request, RETURN_ACCESS_DENIED)
    return purchase


def _posted_purchase_return(request, pk, return_id):
    purchase = _posted_purchase(request, pk)
    returned = purchase.purchase_returns.filter(pk=return_id, inventory_return__isnull=False).first()
    if returned is None:
        deny_scope(request, RETURN_ACCESS_DENIED)
    return returned


@erp_operations(
    GET=OperationSpec(operation_id="purchases.document.return.list", permission_key=VIEW_PERMISSION, **PURCHASE_TARGET),
    POST=OperationSpec(operation_id="purchases.document.return.create", permission_key=RETURN_PERMISSION, **PURCHASE_TARGET),
)
@api_view(["GET", "HEAD", "POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def purchase_returns(request, pk):
    purchase = _posted_purchase(request, pk)
    if request.method == "POST":
        return _post_return(request, purchase)
    query = BoundedPageQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    can_create = HasErpOperation.allows_additional_method(request, "POST")
    return Response({
        "can_create": can_create,
        "sources": _eligible_sources(purchase) if can_create else [],
        "history": _history(request, purchase, page=query.validated_data["page"], size=query.validated_data["page_size"]),
    })


@erp_operations(POST=OperationSpec(operation_id=REVERSE_OPERATION, permission_key=RETURN_PERMISSION, **PURCHASE_TARGET))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def reverse_posted_return(request, pk, return_id):
    returned = _posted_purchase_return(request, pk, return_id)
    key = _operation_key(request, "purchase-return-reversal", pk, return_id)
    payload = PurchaseReturnReversalInput(data=request.data)
    payload.is_valid(raise_exception=True)
    return _apply_return(
        lambda: reverse_purchase_return(
            returned, reason=payload.validated_data["reason"], user=request.user, idempotency_key=key, require_open_period=True,
        ),
        key=key, operation=PURCHASE_RETURN_REVERSE_OPERATION, success_status=status.HTTP_200_OK,
    )


def _refund_record(refund, *, may_reverse, may_view_journal):
    record = {
        "id": refund.pk, "document_number": refund.document_number, "refund_date": refund.refund_date,
        "status": refund.status, "reason": refund.reason,
        "claim_amount": str(refund.claim_amount), "claim_currency": refund.claim_currency.code,
        "refund_amount": str(refund.refund_amount), "refund_currency": refund.refund_currency.code,
        "agreed_rate": format(refund.agreed_rate, ".8f"), "rate_direction": refund.rate_direction,
        "can_reverse": may_reverse and refund.status == SupplierRefundStatus.POSTED and refund.journal_entry_id is not None,
    }
    if may_view_journal and refund.journal_entry_id:
        record["journal_number"] = refund.journal_entry.number
        cross = getattr(refund, "cross_currency_refund", None)
        if cross:
            record["claim_journal_number"] = cross.claim_journal.number
    reversal = getattr(refund, "reversal", None)
    if reversal is not None:
        detail = {
            "reason": reversal.reason, "reversed_at": reversal.reversed_at,
            "reversed_by": reversal.created_by.get_username() if reversal.created_by else None,
        }
        if may_view_journal:
            detail["journal_number"] = reversal.journal_entry.number
            if refund.claim_reversal_number is not None:
                detail["claim_journal_number"] = refund.claim_reversal_number
        record["reversal"] = detail
    return record


def _post_supplier_refund(request, returned):
    key = _operation_key(request, "purchase-refund", returned.purchase_id, returned.pk)
    payload = SupplierRefundInput(data=request.data)
    payload.is_valid(raise_exception=True)
    try:
        refund = create_supplier_refund(
            purchase_return=returned, user=request.user, idempotency_key=key, require_open_period=True,
            **payload.validated_data,
        )
    except PeriodValidationError as exc:
        return Response({"error": {"code": "purchase_refund_post_period", "message": str(exc)}}, status=status.HTTP_409_CONFLICT)
    except (SupplierRefundValidationError, JournalValidationError, PartyLedgerValidationError):
        return Response({"error": {"code": "purchase_refund_unavailable"}}, status=status.HTTP_409_CONFLICT)
    return Response({"id": refund.pk}, status=status.HTTP_201_CREATED)


def _refund_entry(returned):
    currencies = Currency.objects.filter(is_active=True)
    if not returned.currency.is_base:
        currencies = currencies.filter(Q(pk=returned.currency_id) | Q(is_base=True))
    return {
        "claim_currency": returned.currency.code,
        "base_currency": Currency.objects.filter(is_base=True).values_list("code", flat=True).first(),
        "remaining_claim": format(max(Decimal("0.00"), remaining_supplier_claim(returned)), ".2f"),
        "return_date": returned.return_date,
        "currencies": list(currencies.values_list("code", flat=True)),
    }


@erp_operations(
    GET=OperationSpec(operation_id=REFUND_VIEW_OPERATION, permission_key="purchases.supplierrefund.view", **PURCHASE_TARGET),
    POST=OperationSpec(operation_id=REFUND_CREATE_OPERATION, permission_key="purchases.supplierrefund.create", **PURCHASE_TARGET),
)
@api_view(["GET", "HEAD", "POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def posted_return_refunds(request, pk, return_id):
    returned = _posted_purchase_return(request, pk, return_id)
    if request.method == "POST":
        return _post_supplier_refund(request, returned)
    query = BoundedPageQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    page, size = query.validated_data["page"], query.validated_data["page_size"]
    may_reverse = HasErpOperation.allows_projection_for_operation(request, REFUND_REVERSE_OPERATION)
    may_view_journal = HasErpOperation.allows_object_projection(request, POSTED_JOURNAL_PROJECTION)
    rows = returned.refunds.select_related("claim_currency", "refund_currency", "reversal__created_by")
    if may_view_journal:
        claim_reversal_number = JournalEntry.objects.filter(
            reverses_id=OuterRef("cross_currency_refund__claim_journal_id"),
        ).order_by("pk").values("number")[:1]
        rows = rows.select_related("journal_entry", "reversal__journal_entry", "cross_currency_refund__claim_journal")
        rows = rows.annotate(claim_reversal_number=Subquery(claim_reversal_number))
    start = (page - 1) * size
    results = [
        _refund_record(row, may_reverse=may_reverse, may_view_journal=may_view_journal)
        for row in rows.order_by("-refund_date", "-pk")[start:start + size]
    ]
    may_create = returned.status == PurchaseReturnStatus.POSTED and HasErpOperation.allows_additional_method(request, "POST")
    return Response({"count": rows.count(), "page": page, "page_size": size, "results": results,
                     "entry": _refund_entry(returned) if may_create else None})


@erp_operations(POST=OperationSpec(
    operation_id=REFUND_REVERSE_OPERATION, permission_key="purchases.supplierrefund.reverse", **PURCHASE_TARGET,
))
@api_view(["POST"])
@authentication_classes([SessionAuthentication])
@parser_classes([JSONParser])
@permission_classes([IsAuthenticatedForERP, RequireStrictRBAC, HasErpOperation])
def reverse_posted_return_refund(request, pk, return_id, refund_id):
    returned = _posted_purchase_return(request, pk, return_id)
    if not returned.refunds.filter(pk=refund_id).exists():
        deny_scope(request, RETURN_ACCESS_DENIED)
    key = _operation_key(request, "purchase-refund-reversal", pk, return_id, refund_id)
    payload = PurchaseReturnReversalInput(data=request.data)
    payload.is_valid(raise_exception=True)
    try:
        reverse_supplier_refund(
            refund_id, reason=payload.validated_data["reason"], user=request.user, idempotency_key=key, require_open_period=True,
        )
    except PeriodValidationError as exc:
        return Response({"error": {"code": "purchase_refund_period", "message": str(exc)}}, status=status.HTTP_409_CONFLICT)
    except (SupplierRefundValidationError, JournalValidationError, PartyLedgerValidationError):
        return Response({"error": {"code": "purchase_refund_unavailable"}}, status=status.HTTP_409_CONFLICT)
    return Response({"id": refund_id})
