"""Phase 7.1 purchase foundation and atomic purchase receipt posting."""

import hashlib
import json
from datetime import date as date_class
from decimal import Decimal, InvalidOperation

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from accounting.coa import CANONICAL_COA
from accounting.models import Account
from accounting.services import JournalValidationError, post_journal
from core.dates import gregorian_to_jalali
from core.idempotency import DuplicateOperationError, IdempotencyRecord, idempotent_operation
from core.money import normalize_rate, quantize_half_up, to_decimal
from currencies.models import Currency
from documents.services import next_document_number
from fiscal_periods.services import assert_posting_date_open, lock_open_posting_period
from inventory.services import InventoryValidationError, receive_stock, resolve_currency
from inventory.stock import stock_for
from party_ledger.services import attribute_journal_line
from parties.models import Party
from parties.services import PartyValidationError, resolve_party
from products.models import Product
from products.services import ProductValidationError, resolve_product
from security.models import AuditAction
from security.services import record_audit_event
from warehouses.models import Warehouse
from warehouses.services import WarehouseValidationError, resolve_warehouse

from .models import (
    EDITABLE_PURCHASE_STATUSES, Purchase, PurchaseDeliveryMode, PurchaseFinancialPosting, PurchaseLine, PurchaseStatus,
)


class PurchaseValidationError(ValueError):
    """Deterministic purchase-domain rejection."""


class PurchaseReturnRefunded(PurchaseValidationError):
    """An active supplier refund must be reversed before its source return."""


PURCHASE_POST_OPERATION = "purchase.post"
PURCHASE_RETURN_POST_OPERATION = "purchase-return.post"
PURCHASE_RETURN_REVERSE_OPERATION = "purchase-return.reverse"
PAYABLE_ACCOUNT = "2110"


def _actor(user):
    if user is None:
        return None
    if not getattr(user, "is_authenticated", False):
        raise PurchaseValidationError("Authorization required for purchase operations.")
    return user


def _date(value, field):
    if isinstance(value, date_class):
        return value
    if isinstance(value, str):
        from django.utils.dateparse import parse_date
        parsed = parse_date(value)
        if parsed:
            return parsed
    raise PurchaseValidationError(f"{field} must be a date.")


def _money(value, field):
    try:
        result = quantize_half_up(to_decimal(value), 2)
    except (InvalidOperation, TypeError, ValueError, ArithmeticError) as exc:
        raise PurchaseValidationError(f"{field} must be a valid amount.") from exc
    if result < 0:
        raise PurchaseValidationError(f"{field} cannot be negative.")
    return result


def _price(value):
    try:
        result = quantize_half_up(to_decimal(value), 4)
    except (InvalidOperation, TypeError, ValueError, ArithmeticError) as exc:
        raise PurchaseValidationError("Unit price must be a valid amount.") from exc
    if result < 0:
        raise PurchaseValidationError("Unit price cannot be negative.")
    return result


def _quantity(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PurchaseValidationError("Quantity must be a positive integer.")
    return value


def _weight_kg(value):
    if value is None or value == "":
        return None
    try:
        weight = quantize_half_up(to_decimal(value), 4)
    except (InvalidOperation, TypeError, ValueError, ArithmeticError) as exc:
        raise PurchaseValidationError("Measured weight must be a valid positive kg value.") from exc
    if weight <= 0:
        raise PurchaseValidationError("Measured weight must be positive.")
    return weight


def _resolve_supplier(ref):
    try:
        party = resolve_party(ref)
    except PartyValidationError as exc:
        raise PurchaseValidationError(str(exc)) from exc
    if not party.is_supplier:
        raise PurchaseValidationError("Party is not a supplier.")
    if not party.is_active:
        raise PurchaseValidationError("Supplier is not active.")
    return party


def _resolve_product(ref):
    try:
        product = resolve_product(ref)
    except ProductValidationError as exc:
        raise PurchaseValidationError(str(exc)) from exc
    if not product.is_active:
        raise PurchaseValidationError("Product is not active.")
    return product


def _resolve_warehouse(ref):
    try:
        warehouse = resolve_warehouse(ref)
    except WarehouseValidationError as exc:
        raise PurchaseValidationError(str(exc)) from exc
    if not warehouse.is_active:
        raise PurchaseValidationError("Warehouse is not active.")
    return warehouse


def _rate(currency, rate, rate_date, purchase_date):
    if currency.is_base:
        if rate is not None and normalize_rate(to_decimal(rate)) != Decimal("1.0000"):
            raise PurchaseValidationError("A base-currency purchase must use rate 1.")
        return Decimal("1.0000"), purchase_date
    if rate is None:
        raise PurchaseValidationError("A foreign-currency purchase requires an exchange rate.")
    try:
        value = normalize_rate(to_decimal(rate))
    except (InvalidOperation, TypeError, ValueError, ArithmeticError) as exc:
        raise PurchaseValidationError("Exchange rate must be positive.") from exc
    if value <= 0 or rate_date is None:
        raise PurchaseValidationError("A positive exchange rate and rate date are required.")
    return value, _date(rate_date, "rate_date")


def _allocate(lines, discount):
    gross = sum((row["gross"] for row in lines), Decimal("0.00"))
    if discount > gross:
        raise PurchaseValidationError("Discount cannot exceed gross purchase value.")
    allocated = Decimal("0.00")
    for index, row in enumerate(lines):
        if index == len(lines) - 1:
            share = discount - allocated
        elif gross == 0:
            share = Decimal("0.00")
        else:
            share = quantize_half_up(discount * row["gross"] / gross, 2)
        allocated += share
        row["discount"] = share
        row["net"] = row["gross"] - share
    return gross


def _snapshot(purchase):
    return {
        "id": purchase.pk,
        "document_number": purchase.document_number,
        "supplier_id": purchase.supplier_id,
        "warehouse_id": purchase.warehouse_id,
        "delivery_mode": purchase.delivery_mode,
        "currency": purchase.currency.code,
        "purchase_date": purchase.purchase_date.isoformat(),
        "subtotal": str(purchase.subtotal),
        "discount": str(purchase.discount),
        "freight": str(purchase.freight),
        "total": str(purchase.total),
        "status": purchase.status,
        "line_ids": list(purchase.lines.values_list("id", flat=True)),
        "lines": [
            {
                **line,
                "unit_price": str(line["unit_price"]),
                "line_total": str(line["line_total"]),
                "discount_allocated": str(line["discount_allocated"]),
                "net_total": str(line["net_total"]),
                "measured_weight_kg": str(line["measured_weight_kg"]) if line["measured_weight_kg"] is not None else None,
                "freight_allocated": str(line["freight_allocated"]),
            }
            for line in purchase.lines.order_by("id").values(
                "id", "product_id", "quantity", "unit_price", "line_total",
                "discount_allocated", "net_total", "measured_weight_kg", "freight_allocated",
            )
        ],
    }


def _commercial_snapshot(purchase):
    return {**_snapshot(purchase), "description": purchase.description, "exchange_rate": str(purchase.exchange_rate),
            "rate_date": purchase.rate_date.isoformat()}


def _prepare_lines(lines):
    if not isinstance(lines, (list, tuple)) or not lines:
        raise PurchaseValidationError("A purchase requires at least one line.")
    rows = []
    for item in lines:
        if not isinstance(item, dict):
            raise PurchaseValidationError("Each purchase line must be an object.")
        product = _resolve_product(item.get("product"))
        quantity = _quantity(item.get("quantity"))
        unit_price = _price(item.get("unit_price"))
        measured_weight_kg = _weight_kg(item.get("measured_weight_kg"))
        rows.append({"product": product, "quantity": quantity, "unit_price": unit_price,
                     "measured_weight_kg": measured_weight_kg,
                     "gross": quantize_half_up(unit_price * quantity, 2)})
    return rows


def _allocate_freight(rows, freight):
    """Allocate shared freight by measured shipment weight, with exact cents reconciliation."""
    allocated = Decimal("0.00")
    if not rows:
        return
    if freight == 0:
        for row in rows:
            row["freight_allocated"] = Decimal("0.00")
        return
    if len(rows) == 1:
        rows[0]["freight_allocated"] = freight
        return
    if any(row.get("measured_weight_kg") is None or row["measured_weight_kg"] <= 0 for row in rows):
        raise PurchaseValidationError(
            "Positive shared freight across multiple lines requires a positive measured_weight_kg on every line."
        )
    total_weight = sum((row["measured_weight_kg"] for row in rows), Decimal("0.0000"))
    for index, row in enumerate(rows):
        if index == len(rows) - 1:
            share = freight - allocated
        else:
            share = quantize_half_up(freight * row["measured_weight_kg"] / total_weight, 2)
            share = min(max(share, Decimal("0.00")), freight - allocated)
        row["freight_allocated"] = share
        allocated += share


def _totals(rows, discount, freight):
    discount = _money(discount, "Discount")
    freight = _money(freight, "Freight")
    subtotal = sum((row["gross"] for row in rows), Decimal("0.00"))
    _allocate(rows, discount)
    _allocate_freight(rows, freight)
    return subtotal, discount, freight, subtotal - discount + freight


def create_purchase(*, supplier, purchase_date, currency, warehouse, lines,
                    discount=0, freight=0, rate=None, rate_date=None,
                    description="", user=None, document_number=None,
                    delivery_mode=PurchaseDeliveryMode.IMMEDIATE):
    actor = _actor(user)
    supplier = _resolve_supplier(supplier)
    warehouse = _resolve_warehouse(warehouse)
    purchase_day = _date(purchase_date, "purchase_date")
    currency = resolve_currency(currency)
    if not currency.is_active:
        raise PurchaseValidationError("Currency is not active.")
    try:
        delivery_mode = PurchaseDeliveryMode(delivery_mode)
    except ValueError as exc:
        raise PurchaseValidationError("Invalid purchase delivery mode.") from exc
    rate_value, rate_day = _rate(currency, rate, rate_date, purchase_day)
    rows = _prepare_lines(lines)
    subtotal, discount, freight, total = _totals(rows, discount, freight)
    if document_number is None:
        document_number = next_document_number("PI", int(gregorian_to_jalali(purchase_day).split("/")[0]))
    if not isinstance(document_number, str) or not document_number.strip():
        raise PurchaseValidationError("Document number is required.")
    with transaction.atomic():
        purchase = Purchase.objects.create(
            document_number=document_number.strip(), supplier=supplier,
            purchase_date=purchase_day, currency=currency, exchange_rate=rate_value,
            rate_date=rate_day, warehouse=warehouse, delivery_mode=delivery_mode,
            description=str(description).strip(), subtotal=subtotal, discount=discount,
            freight=freight, total=total,
            status=PurchaseStatus.DRAFT, created_by=actor,
        )
        for row in rows:
            PurchaseLine.objects.create(
                purchase=purchase, product=row["product"], quantity=row["quantity"],
                unit_price=row["unit_price"], line_total=row["gross"],
                discount_allocated=row["discount"], net_total=row["net"],
                measured_weight_kg=row["measured_weight_kg"], freight_allocated=row["freight_allocated"],
            )
        record_audit_event(user=actor, action=AuditAction.CREATE, entity="Purchase",
                           entity_id=purchase.pk, reference=purchase.document_number,
                           previous_state=None, new_state=_snapshot(purchase), reason="")
    return purchase


_UNSET = object()


def update_purchase(purchase, *, supplier=_UNSET, purchase_date=_UNSET, currency=_UNSET,
                    warehouse=_UNSET, delivery_mode=_UNSET, description=_UNSET,
                    discount=_UNSET, freight=_UNSET, rate=_UNSET, rate_date=_UNSET,
                    lines=_UNSET, correction_version=None, user=None):
    """Recalculate draft terms or edit a purchase returned for correction."""
    actor = _actor(user)
    try:
        purchase_id = purchase.pk if isinstance(purchase, Purchase) else purchase
        with transaction.atomic():
            current = Purchase.objects.select_for_update().get(pk=purchase_id)
            if current.status not in EDITABLE_PURCHASE_STATUSES:
                raise PurchaseValidationError("Only a draft purchase can be edited.")
            correcting = current.status == PurchaseStatus.RETURNED
            if (current.submitted_version if correcting else None) != correction_version:
                raise PurchaseValidationError("Reload the returned purchase before saving corrections.")
            snapshot = _commercial_snapshot if correcting else _snapshot
            old_state = snapshot(current)
            supplier = current.supplier if supplier is _UNSET else _resolve_supplier(supplier)
            warehouse = current.warehouse if warehouse is _UNSET else _resolve_warehouse(warehouse)
            delivery_mode = current.delivery_mode if delivery_mode is _UNSET else delivery_mode
            try:
                delivery_mode = PurchaseDeliveryMode(delivery_mode)
            except ValueError as exc:
                raise PurchaseValidationError("Invalid purchase delivery mode.") from exc
            if correcting and current.delivery_mode != delivery_mode:
                raise PurchaseValidationError("Corrections must preserve the submitted purchase delivery mode.")
            purchase_day = current.purchase_date if purchase_date is _UNSET else _date(purchase_date, "purchase_date")
            currency = current.currency if currency is _UNSET else resolve_currency(currency)
            if not currency.is_active:
                raise PurchaseValidationError("Currency is not active.")
            rate_input = current.exchange_rate if rate is _UNSET else rate
            rate_date_input = current.rate_date if rate_date is _UNSET else rate_date
            rate_value, rate_day = _rate(currency, rate_input, rate_date_input, purchase_day)
            new_discount = current.discount if discount is _UNSET else discount
            new_freight = current.freight if freight is _UNSET else freight
            if lines is _UNSET:
                lines = list(current.lines.order_by("id").values("product", "quantity", "unit_price", "measured_weight_kg"))
                lines = [{**row, "product": row["product"]} for row in lines]
            rows = _prepare_lines(lines)
            subtotal, new_discount, new_freight, total = _totals(rows, new_discount, new_freight)
            current.supplier = supplier
            current.purchase_date = purchase_day
            current.currency = currency
            current.exchange_rate = rate_value
            current.rate_date = rate_day
            current.warehouse = warehouse
            current.delivery_mode = delivery_mode
            current.description = current.description if description is _UNSET else str(description).strip()
            current.subtotal = subtotal
            current.discount = new_discount
            current.freight = new_freight
            current.total = total
            current.save(update_fields=["supplier", "purchase_date", "currency", "exchange_rate",
                                        "rate_date", "warehouse", "delivery_mode", "description", "subtotal",
                                        "discount", "freight", "total"])
            current.lines.all().delete()
            for row in rows:
                PurchaseLine.objects.create(
                    purchase=current, product=row["product"], quantity=row["quantity"],
                    unit_price=row["unit_price"], line_total=row["gross"],
                    discount_allocated=row["discount"], net_total=row["net"],
                    measured_weight_kg=row["measured_weight_kg"], freight_allocated=row["freight_allocated"],
                )
            new_state = snapshot(current)
            if correcting:
                old_state["submitted_version"] = new_state["submitted_version"] = correction_version
            record_audit_event(user=actor, action=AuditAction.UPDATE, entity="Purchase",
                               entity_id=current.pk, reference=current.document_number,
                               previous_state=old_state, new_state=new_state,
                               reason="Corrected a returned purchase" if correcting else "")
            return current
    except Purchase.DoesNotExist as exc:
        raise PurchaseValidationError("Purchase does not exist.") from exc


def update_purchase_line(line, *, product=_UNSET, quantity=_UNSET, unit_price=_UNSET, measured_weight_kg=_UNSET, user=None):
    """Edit one draft line through the Purchase recalculation boundary."""
    try:
        current = line if isinstance(line, PurchaseLine) else PurchaseLine.objects.get(pk=line)
    except PurchaseLine.DoesNotExist as exc:
        raise PurchaseValidationError("Purchase line does not exist.") from exc
    purchase = current.purchase
    rows = []
    for item in purchase.lines.order_by("id"):
        rows.append({
            "product": item.product if item.pk != current.pk or product is _UNSET else product,
            "quantity": item.quantity if item.pk != current.pk or quantity is _UNSET else quantity,
            "unit_price": item.unit_price if item.pk != current.pk or unit_price is _UNSET else unit_price,
            "measured_weight_kg": item.measured_weight_kg if item.pk != current.pk or measured_weight_kg is _UNSET else measured_weight_kg,
        })
    return update_purchase(purchase, lines=rows, user=user)


def validate_purchase(purchase):
    """Revalidate the complete draft immediately before posting."""
    if not isinstance(purchase, Purchase) or purchase.pk is None:
        raise PurchaseValidationError("A persisted Purchase is required.")
    _resolve_supplier(purchase.supplier)
    _resolve_warehouse(purchase.warehouse)
    currency = resolve_currency(purchase.currency)
    if not currency.is_active:
        raise PurchaseValidationError("Currency is not active.")
    _rate(currency, purchase.exchange_rate, purchase.rate_date, purchase.purchase_date)
    try:
        PurchaseDeliveryMode(purchase.delivery_mode)
    except ValueError as exc:
        raise PurchaseValidationError("Invalid purchase delivery mode.") from exc
    if not isinstance(purchase.description, str):
        raise PurchaseValidationError("Description must be text.")
    lines = list(purchase.lines.select_related("product").order_by("id"))
    if not lines:
        raise PurchaseValidationError("A purchase requires at least one line.")
    rows = []
    for line in lines:
        product = _resolve_product(line.product)
        quantity = _quantity(line.quantity)
        unit_price = _price(line.unit_price)
        gross = quantize_half_up(unit_price * quantity, 2)
        if line.line_total != gross:
            raise PurchaseValidationError("Purchase line total is inconsistent.")
        rows.append({"product": product, "quantity": quantity, "unit_price": unit_price,
                     "measured_weight_kg": _weight_kg(line.measured_weight_kg), "gross": gross})
    discount = _money(purchase.discount, "Discount")
    freight = _money(purchase.freight, "Freight")
    subtotal = sum((row["gross"] for row in rows), Decimal("0.00"))
    _allocate(rows, discount)
    _allocate_freight(rows, freight)
    for row, line in zip(rows, lines):
        if line.discount_allocated != row["discount"] or line.net_total != row["net"]:
            raise PurchaseValidationError("Purchase line discount allocation is inconsistent.")
        if line.freight_allocated != row["freight_allocated"]:
            raise PurchaseValidationError("Purchase line freight allocation is inconsistent.")
    total = subtotal - discount + freight
    if purchase.subtotal != subtotal or purchase.total != total:
        raise PurchaseValidationError("Purchase totals are inconsistent.")
    return purchase


def _fingerprint(purchase):
    if isinstance(purchase, dict):
        payload = purchase
    else:
        payload = {
            "purchase_id": purchase.pk, "document_number": purchase.document_number,
            "status": purchase.status, "supplier_id": purchase.supplier_id,
            "purchase_date": purchase.purchase_date.isoformat(), "currency_id": purchase.currency_id,
            "rate": str(purchase.exchange_rate), "rate_date": purchase.rate_date.isoformat(),
            "warehouse_id": purchase.warehouse_id, "delivery_mode": purchase.delivery_mode,
            "discount": str(purchase.discount),
            "freight": str(purchase.freight), "description": purchase.description,
            "lines": list(purchase.lines.values("product_id", "quantity", "unit_price", "net_total", "measured_weight_kg", "freight_allocated")),
        }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _existing_retry(key, fingerprint):
    record = IdempotencyRecord.objects.get(key=key)
    body = record.response_body or {}
    if body.get("fingerprint") != fingerprint:
        raise PurchaseValidationError("This idempotency key was used for a different purchase.")
    purchase_id = body.get("purchase_id")
    if not purchase_id:
        raise DuplicateOperationError("Original purchase is still in progress; retry.")
    return Purchase.objects.get(pk=purchase_id)


def _lock_receipt_inventory(purchase):
    # Match the inventory and sale posting lock order before writing financial effects.
    products = Product.objects.select_for_update().filter(pk__in=purchase.lines.values("product_id")).order_by("pk")
    list(products.values_list("pk", flat=True))
    Warehouse.objects.select_for_update().only("pk").get(pk=purchase.warehouse_id)


@transaction.atomic
def _post_effects(purchase, actor, idempotency_key, *, approval=None):
    if approval is None:
        purchase = Purchase.objects.select_for_update().select_related("supplier", "currency").get(pk=purchase.pk)
        if purchase.status == PurchaseStatus.POSTED:
            return purchase
        if purchase.status != PurchaseStatus.DRAFT:
            raise PurchaseValidationError("Only a draft purchase can be posted.")
        _lock_receipt_inventory(purchase)
    elif (
        purchase.status != PurchaseStatus.APPROVED or purchase.pk != approval.purchase_id
        or purchase.submitted_version != approval.version
    ):
        raise PurchaseValidationError("Only the approved purchase version can be posted.")
    validate_purchase(purchase)
    assert_posting_date_open(purchase.purchase_date)
    from inventory.services import resolve_warehouse_account
    if purchase.delivery_mode == PurchaseDeliveryMode.IN_TRANSIT:
        # Each lot must be receivable through a positive 1430 journal, even
        # when the invoice as a whole has other, positive-value lines.
        if purchase.lines.filter(net_total=0, freight_allocated=0).exists():
            raise PurchaseValidationError("Each Transit line needs a positive value including freight.")
        inventory_account = Account.objects.get(code="1430")
        inventory_description = f"Goods in Transit {purchase.document_number}"
    else:
        inventory_account = resolve_warehouse_account(purchase.warehouse)
        inventory_description = f"Inventory receipt {purchase.document_number}"
    payable = Account.objects.get(code=PAYABLE_ACCOUNT)
    journal_lines = [{"account": inventory_account, "debit": purchase.total,
                      "description": inventory_description, "reference": purchase.document_number},
                     {"account": payable, "credit": purchase.total,
                      "description": f"Supplier payable {purchase.document_number}", "reference": purchase.document_number}]
    journal = post_journal(
        number=next_document_number("JE", int(gregorian_to_jalali(purchase.purchase_date).split("/")[0])),
        posting_date=purchase.purchase_date, description=purchase.description or f"Purchase {purchase.document_number}",
        lines=journal_lines, source_type="PURCHASE", source_id=purchase.document_number,
        currency=purchase.currency, rate=purchase.exchange_rate, rate_date=purchase.rate_date,
        created_by=actor, idempotency_key=f"{idempotency_key}:journal" if idempotency_key else None,
    )
    payable_line = journal.lines.get(account__code=PAYABLE_ACCOUNT)
    attribute_journal_line(payable_line, party=purchase.supplier, user=actor)
    movement_ids = []
    movement_references = []
    transit_lot_ids = []
    if purchase.delivery_mode == PurchaseDeliveryMode.IMMEDIATE:
        for line in purchase.lines.select_related("product"):
            unit_cost = quantize_half_up((line.net_total + line.freight_allocated) / Decimal(line.quantity), 4)
            movement_reference = f"{purchase.document_number}:LINE:{line.pk}"
            movement = receive_stock(product=line.product, warehouse=purchase.warehouse, quantity=line.quantity,
                                     unit_cost=unit_cost, currency=purchase.currency,
                                     rate=purchase.exchange_rate, rate_date=purchase.rate_date,
                                     movement_date=purchase.purchase_date, reference=movement_reference,
                                     description=purchase.description, user=actor, party=purchase.supplier,
                                     idempotency_key=f"{purchase.document_number}:line:{line.pk}")
            from sales.services import resolve_negative_obligations
            resolve_negative_obligations(receipt_movement=movement)
            movement_ids.append(movement.pk)
            movement_references.append(movement.reference)
    else:
        from goods_in_transit.services import create_transit_lot
        for line in purchase.lines.select_related("product"):
            unit_cost = quantize_half_up((line.net_total + line.freight_allocated) / Decimal(line.quantity), 4)
            lot = create_transit_lot(
                purchase=purchase, purchase_line=line, unit_cost=unit_cost,
                user=actor, journal_entry=journal,
                idempotency_key=f"{purchase.document_number}:transit:{line.pk}",
            )
            transit_lot_ids.append(lot.pk)
    previous = _snapshot(purchase)
    purchase.status = PurchaseStatus.POSTED
    purchase.posted_at = timezone.now()
    if approval is None:
        purchase.save(update_fields=["status", "posted_at", "created_at"])
    else:
        updated = Purchase.objects.all()._post_approved_version(
            pk=purchase.pk, version=approval.version, posted_at=purchase.posted_at,
        )
        if not updated:
            raise PurchaseValidationError("The approved purchase changed during posting.")
        PurchaseFinancialPosting.objects.create(approval=approval, journal_entry=journal, posted_by=actor)
    posted_state = _snapshot(purchase)
    posted_state.update({
        "journal_entry_id": journal.pk,
        "journal_number": journal.number,
        "stock_movement_ids": movement_ids,
        "stock_movement_references": movement_references,
        "transit_lot_ids": transit_lot_ids,
    })
    if approval is not None:
        posted_state.update({
            "approval_id": approval.pk, "submitted_version": approval.version, "invoice_id": approval.invoice_id,
        })
    record_audit_event(user=actor, action=AuditAction.POST, entity="Purchase", entity_id=purchase.pk,
                       reference=purchase.document_number, previous_state=previous,
                       new_state=posted_state, reason="")
    return purchase


def post_purchase(*, purchase, user=None, idempotency_key=None):
    actor = _actor(user)
    if not isinstance(purchase, Purchase):
        try:
            purchase = Purchase.objects.get(pk=purchase)
        except Purchase.DoesNotExist as exc:
            raise PurchaseValidationError("Purchase does not exist.") from exc
    fingerprint = _fingerprint(purchase)
    if idempotency_key is None:
        return _post_effects(purchase, actor, None)
    try:
        with idempotent_operation(key=idempotency_key, operation=PURCHASE_POST_OPERATION) as record:
            with transaction.atomic():
                result = _post_effects(purchase, actor, idempotency_key)
                record.response_body = {"purchase_id": result.pk, "fingerprint": fingerprint}
                record.save(update_fields=["response_body"])
                return result
    except DuplicateOperationError:
        if IdempotencyRecord.objects.filter(key=idempotency_key).exists():
            return _existing_retry(idempotency_key, fingerprint)
        raise


# ---------------------------------------------------------------------------
# Phase 11 — Purchase Return financial workflow
# ---------------------------------------------------------------------------

from inventory.models import InventoryReturn, MovementType, StockMovement
from inventory.services import purchase_return as inventory_purchase_return
from inventory.services import receive_stock, resolve_warehouse_account
from accounting.services import reverse_journal
from party_ledger.services import attribute_journal_line
from purchases.models import PurchaseReturn, PurchaseReturnStatus, PurchaseReturnReversal


def _purchase_return_year(day):
    return int(gregorian_to_jalali(day).split("/")[0])


@transaction.atomic
def post_purchase_return(*, purchase, product, quantity, source_movement,
                         return_date, reason, user=None,
                         document_number=None, idempotency_key=None,
                         acknowledge_negative=False, require_open_period=False):
    actor = _actor(user)
    if not isinstance(idempotency_key, str) or not idempotency_key or len(idempotency_key) > 128:
        raise PurchaseValidationError("A valid idempotency key is required.")
    if not isinstance(reason, str) or not reason.strip():
        raise PurchaseValidationError("A purchase return reason is required.")
    purchase_id = getattr(purchase, "pk", purchase)
    source_id = getattr(source_movement, "pk", source_movement)
    product_id = getattr(product, "pk", product)
    day = _date(return_date, "return_date")
    fingerprint = _fingerprint({
        "purchase_id": purchase_id, "source_id": source_id, "product_id": product_id,
        "quantity": quantity, "return_date": day, "reason": reason.strip(),
        "document_number": document_number or "",
    })
    try:
        with idempotent_operation(key=idempotency_key, operation=PURCHASE_RETURN_POST_OPERATION) as idem:
            with transaction.atomic():
                purchase = Purchase.objects.select_for_update().select_related(
                    "supplier", "currency"
                ).get(pk=purchase_id)
                if purchase.status != PurchaseStatus.POSTED:
                    raise PurchaseValidationError("Only a posted purchase can be returned.")
                if day < purchase.purchase_date:
                    raise PurchaseValidationError("Return date cannot precede the purchase date.")
                if require_open_period:
                    lock_open_posting_period(day)
                else:
                    assert_posting_date_open(day)
                source = StockMovement.objects.select_for_update(of=("self",)).select_related(
                    "product", "warehouse", "currency", "source_party"
                ).get(pk=source_id)
                if source.movement_type != MovementType.PURCHASE_RECEIPT:
                    raise PurchaseValidationError("Purchase return source must be a purchase receipt.")
                if source.product_id != product_id or source.warehouse_id != purchase.warehouse_id:
                    raise PurchaseValidationError("Return product/warehouse does not match the purchase receipt.")
                if source.source_party_id != purchase.supplier_id:
                    raise PurchaseValidationError("Purchase receipt supplier does not match the purchase supplier.")
                if not source.reference.startswith(f"{purchase.document_number}:LINE:"):
                    raise PurchaseValidationError("Purchase receipt does not belong to the selected purchase.")
                if source.currency_id != purchase.currency_id:
                    raise PurchaseValidationError("Purchase return currency must match the purchase.")
                if document_number is None:
                    document_number = next_document_number("PRTN", _purchase_return_year(day))
                if PurchaseReturn.objects.filter(document_number=document_number).exists():
                    raise PurchaseValidationError("Purchase return document number already exists.")
                inv_return = inventory_purchase_return(
                    product=source.product, warehouse=source.warehouse,
                    supplier=purchase.supplier, source_movement=source,
                    quantity=quantity, source_document=source.reference,
                    movement_date=day, description=reason.strip(), user=actor,
                    idempotency_key=f"{idempotency_key}:inventory",
                    acknowledge_negative=acknowledge_negative,
                )
                amount = quantize_half_up(
                    source.unit_cost * Decimal(str(inv_return.quantity)), 2
                )
                if amount <= 0:
                    raise PurchaseValidationError("Purchase return value must be greater than zero.")
                inventory_account = resolve_warehouse_account(purchase.warehouse)
                payable = Account.objects.get(code=PAYABLE_ACCOUNT)
                journal = post_journal(
                    number=next_document_number("JE", _purchase_return_year(day)),
                    posting_date=day,
                    description=f"Purchase return {document_number}",
                    lines=[
                        {"account": payable, "debit": amount, "reference": document_number,
                         "description": f"Supplier claim for purchase return {document_number}"},
                        {"account": inventory_account, "credit": amount, "reference": document_number,
                         "description": f"Remove returned inventory {document_number}"},
                    ],
                    source_type="PURCHASE_RETURN", source_id=document_number,
                    currency=source.currency, rate=source.rate, rate_date=source.rate_date,
                    created_by=actor, idempotency_key=f"{idempotency_key}:journal",
                )
                attribute_journal_line(journal.lines.get(account=payable), party=purchase.supplier, user=actor)
                result = PurchaseReturn.objects.create(
                    document_number=document_number, purchase=purchase,
                    inventory_return=inv_return, supplier=purchase.supplier,
                    warehouse=purchase.warehouse, currency=source.currency,
                    return_date=day, quantity=inv_return.quantity, amount=amount,
                    journal_entry=journal, status=PurchaseReturnStatus.POSTED,
                    reason=reason.strip(), idempotency_key=idempotency_key, created_by=actor,
                )
                idem.response_body = {"purchase_return_id": result.pk, "fingerprint": fingerprint}
                idem.save(update_fields=["response_body"])
                record_audit_event(
                    user=actor, action=AuditAction.CREATE, entity="PurchaseReturn",
                    entity_id=result.pk, reference=document_number,
                    previous_state=None,
                    new_state={"document_number": document_number, "purchase_id": purchase.pk,
                               "inventory_return_id": inv_return.pk, "quantity": result.quantity,
                               "amount": str(amount), "journal_entry_id": journal.pk},
                    reason=reason.strip(),
                )
                return result
    except DuplicateOperationError:
        record = IdempotencyRecord.objects.filter(key=idempotency_key).first()
        if record is not None and (record.response_body or {}).get("fingerprint") == fingerprint:
            return PurchaseReturn.objects.get(pk=record.response_body["purchase_return_id"])
        raise




def _reprice_transit_freight(lot, claim, actor):
    from .landed_cost_posting import LandedCostPostingError
    from .transit_claim_costs import reprice_transit_freight

    try:
        reprice_transit_freight(lot=lot, claim=claim, actor=actor)
    except LandedCostPostingError as exc:
        raise PurchaseValidationError(str(exc)) from exc


@transaction.atomic
def post_transit_purchase_return(*, purchase, transit_lot, quantity, return_date, reason, user=None, document_number=None, idempotency_key=None):
    """Return owned goods that are still in Transit; creates the same supplier claim as a warehouse return."""
    from goods_in_transit.models import GoodsInTransitLot, TransitLotStatus
    from goods_in_transit.services import pending_transit_custody

    actor = _actor(user)
    if not isinstance(idempotency_key, str) or not idempotency_key or len(idempotency_key) > 128:
        raise PurchaseValidationError("A valid idempotency key is required.")
    if not isinstance(reason, str) or not reason.strip():
        raise PurchaseValidationError("A purchase return reason is required.")
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
        raise PurchaseValidationError("Return quantity must be a positive integer.")
    purchase_id = getattr(purchase, "pk", purchase)
    lot_id = getattr(transit_lot, "pk", transit_lot)
    day = _date(return_date, "return_date")
    fingerprint = _fingerprint({"purchase_id": purchase_id, "transit_lot_id": lot_id, "quantity": quantity, "return_date": day, "reason": reason.strip(), "document_number": document_number or ""})
    try:
        with idempotent_operation(key=idempotency_key, operation="purchase-return.transit.post") as idem:
            with transaction.atomic():
                purchase = Purchase.objects.select_for_update(of=("self",)).select_related(
                    "supplier", "warehouse", "currency"
                ).get(pk=purchase_id)
                if purchase.status != PurchaseStatus.POSTED:
                    raise PurchaseValidationError("Only a posted purchase can be returned.")
                lot = GoodsInTransitLot.objects.select_for_update(of=("self",)).select_related(
                    "currency"
                ).get(pk=lot_id)
                if lot.purchase_id != purchase.pk or lot.status != TransitLotStatus.OPEN:
                    raise PurchaseValidationError("Transit lot does not belong to the posted purchase or is not open.")
                if quantity > lot.remaining_quantity:
                    raise PurchaseValidationError("Return exceeds remaining Transit quantity.")
                if day < purchase.purchase_date:
                    raise PurchaseValidationError("Return date cannot precede the purchase date.")
                if lot.currency_id != purchase.currency_id:
                    raise PurchaseValidationError("Purchase return currency must match the purchase.")
                # Serialize valuation before reserving journal numbers or writing audit rows.
                Product.objects.select_for_update().get(pk=lot.product_id)
                if document_number is None:
                    document_number = next_document_number("PRTN", _purchase_return_year(day))
                if PurchaseReturn.objects.filter(document_number=document_number).exists():
                    raise PurchaseValidationError("Purchase return document number already exists.")
                assert_posting_date_open(day)
                from goods_in_transit.valuation import allocate_transit_base_value
                try:
                    amount = allocate_transit_base_value(lot, quantity)
                except ValueError as exc:
                    raise PurchaseValidationError(str(exc)) from exc
                payable = Account.objects.get(code=PAYABLE_ACCOUNT)
                transit_account = Account.objects.get(code="1430")
                journal = post_journal(
                    number=next_document_number("JE", _purchase_return_year(day)), posting_date=day,
                    description=f"Transit purchase return {document_number}",
                    lines=[
                        {"account": payable, "debit": amount, "reference": document_number, "description": f"Supplier claim for transit return {document_number}"},
                        {"account": transit_account, "credit": amount, "reference": document_number, "description": f"Remove owned Transit {document_number}"},
                    ], source_type="PURCHASE_RETURN", source_id=document_number,
                    currency=lot.currency, rate=lot.rate, rate_date=lot.rate_date,
                    created_by=actor, idempotency_key=f"{idempotency_key}:journal",
                )
                attribute_journal_line(journal.lines.get(account=payable), party=purchase.supplier, user=actor)
                remaining = lot.remaining_quantity - quantity
                lot.remaining_quantity = remaining
                # A supplier claim removes only company property. Customer units
                # still on the road must remain receivable at the destination.
                lot.status = (
                    TransitLotStatus.OPEN if remaining or pending_transit_custody(lot)
                    else TransitLotStatus.CLOSED
                )
                lot.save(allow_state_transition=True, update_fields={"remaining_quantity", "status"})
                result = PurchaseReturn.objects.create(
                    document_number=document_number, purchase=purchase, inventory_return=None, transit_lot=lot,
                    supplier=purchase.supplier, warehouse=purchase.warehouse, currency=lot.currency,
                    return_date=day, quantity=quantity, amount=amount, journal_entry=journal,
                    status=PurchaseReturnStatus.POSTED, reason=reason.strip(), idempotency_key=idempotency_key, created_by=actor,
                )
                _reprice_transit_freight(lot, result, actor)
                idem.response_body = {"purchase_return_id": result.pk, "fingerprint": fingerprint}
                idem.save(update_fields=["response_body"])
                record_audit_event(user=actor, action=AuditAction.CREATE, entity="PurchaseReturn", entity_id=result.pk, reference=document_number, previous_state=None,
                    new_state={"document_number": document_number, "purchase_id": purchase.pk, "transit_lot_id": lot.pk, "quantity": quantity, "amount": str(amount), "journal_entry_id": journal.pk}, reason=reason.strip())
                return result
    except GoodsInTransitLot.DoesNotExist as exc:
        raise PurchaseValidationError("Goods in Transit lot does not exist.") from exc
    except DuplicateOperationError:
        record = IdempotencyRecord.objects.filter(key=idempotency_key).first()
        if record is None or record.operation != "purchase-return.transit.post":
            raise
        body = record.response_body or {}
        if body.get("fingerprint") != fingerprint or not body.get("purchase_return_id"):
            raise PurchaseValidationError("This key was used for a different Transit supplier return.")
        result = PurchaseReturn.objects.get(pk=body["purchase_return_id"])
        if result.created_by_id != getattr(actor, "pk", None):
            raise PurchaseValidationError("This key was used for a different Transit supplier return.")
        return result


@transaction.atomic
def reverse_purchase_return(purchase_return, *, reason, user=None, idempotency_key=None, require_open_period=False):
    actor = _actor(user)
    if not isinstance(reason, str) or not reason.strip():
        raise PurchaseValidationError("A reversal reason is required.")
    if not isinstance(idempotency_key, str) or not idempotency_key or len(idempotency_key) > 128:
        raise PurchaseValidationError("A valid idempotency key is required.")
    return_id = getattr(purchase_return, "pk", purchase_return)
    fingerprint = _fingerprint({"return_id": return_id, "reason": reason.strip()})
    try:
        with idempotent_operation(key=idempotency_key, operation=PURCHASE_RETURN_REVERSE_OPERATION) as idem:
            with transaction.atomic():
                purchase_id = PurchaseReturn.objects.values_list("purchase_id", flat=True).get(pk=return_id)
                Purchase.objects.select_for_update().get(pk=purchase_id)
                result = PurchaseReturn.objects.select_for_update(of=("self",)).select_related(
                    "purchase", "supplier", "currency", "journal_entry"
                ).get(pk=return_id)
                if result.status == PurchaseReturnStatus.REVERSED:
                    if (idem.response_body or {}).get("fingerprint") == fingerprint:
                        return result
                    raise PurchaseValidationError("Purchase return has already been reversed.")
                if require_open_period:
                    lock_open_posting_period(result.return_date)
                else:
                    assert_posting_date_open(result.return_date)
                if result.refunds.filter(status="POSTED").exists():
                    raise PurchaseReturnRefunded(
                        "Reverse all posted Supplier Refunds before reversing the Purchase Return."
                    )
                restored = None
                if result.inventory_return_id:
                    original = result.inventory_return.return_movement
                    restored = receive_stock(
                        product=original.product, warehouse=original.warehouse,
                        quantity=result.quantity, unit_cost=original.unit_cost,
                        currency=original.currency, rate=original.rate, rate_date=original.rate_date,
                        movement_date=result.return_date,
                        reference=f"{result.document_number}:REVERSAL",
                        description=f"Reversal of purchase return {result.document_number}",
                        user=actor, party=result.supplier,
                        idempotency_key=f"{idempotency_key}:inventory",
                    )
                elif result.transit_lot_id:
                    from goods_in_transit.models import GoodsInTransitLot, TransitLotStatus
                    lot = GoodsInTransitLot.objects.select_for_update().get(pk=result.transit_lot_id)
                    if lot.loss_events.exclude(valuation_status="REVERSED").exists():
                        raise PurchaseValidationError(
                            "Reverse the dependent Transit loss valuation before restoring supplier-returned goods."
                        )
                    Product.objects.select_for_update().get(pk=lot.product_id)
                    lot.remaining_quantity += result.quantity
                    lot.status = TransitLotStatus.OPEN
                    lot.save(allow_state_transition=True, update_fields={"remaining_quantity", "status"})
                else:
                    raise PurchaseValidationError("Purchase return has no restorable inventory source.")
                reversal = reverse_journal(result.journal_entry, reason.strip(), actor)
                attribute_journal_line(
                    reversal.lines.get(account__code=PAYABLE_ACCOUNT),
                    party=result.supplier, user=actor,
                )
                result.status = PurchaseReturnStatus.REVERSED
                result.save(allow_reversal=True, update_fields=["status"])
                if result.transit_lot_id:
                    _reprice_transit_freight(lot, result, actor)
                row = PurchaseReturnReversal.objects.create(
                    purchase_return=result, journal_entry=reversal,
                    stock_movement=restored, reason=reason.strip(),
                    idempotency_key=idempotency_key, created_by=actor,
                )
                idem.response_body = {"reversal_id": row.pk, "fingerprint": fingerprint}
                idem.save(update_fields=["response_body"])
                record_audit_event(
                    user=actor, action=AuditAction.REVERSE, entity="PurchaseReturn",
                    entity_id=result.pk, reference=result.document_number,
                    previous_state={"status": PurchaseReturnStatus.POSTED},
                    new_state={"status": PurchaseReturnStatus.REVERSED,
                               "reversal_id": row.pk, "stock_movement_id": restored.pk if restored else None,
                               "journal_reversal_id": reversal.pk},
                    reason=reason.strip(),
                )
                return result
    except PurchaseReturn.DoesNotExist as exc:
        raise PurchaseValidationError("Purchase return does not exist.") from exc
    except DuplicateOperationError:
        record = IdempotencyRecord.objects.filter(key=idempotency_key).first()
        if record is not None and (record.response_body or {}).get("fingerprint") == fingerprint:
            return PurchaseReturn.objects.get(pk=return_id)
        raise
