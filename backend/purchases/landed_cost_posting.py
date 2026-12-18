"""Phase 11 late landed-cost posting and immutable valuation reallocation.

A cost invoice is posted once to inventory / Goods-in-Transit (1430) and
supplier payable (2110). The historical Kardex and posted journals remain
immutable. This service replays the existing AVCO rule with a virtual cost
layer, then posts compensating AFN journals for downstream sales, returns,
transfers and Transit receipts/sales. Unknown/ambiguous flows fail closed.
"""
import hashlib
from collections import defaultdict
from decimal import Decimal
from functools import partial
from itertools import groupby

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from accounting.models import Account, JournalEntry
from accounting.services import post_journal
from core.money import cogs, quantize_half_up
from currencies.models import Currency
from documents.services import next_document_number
from fiscal_periods.services import assert_posting_date_open
from inventory.models import InventoryReturn, MovementType, StockMovement
from inventory.services import resolve_warehouse_account
from party_ledger.services import attribute_journal_line
from security.models import AuditAction
from security.services import record_audit_event

from .models import (
    LandedCostAllocation, LandedCostDocument, LandedCostStatus,
    LandedCostValuationAdjustment, LandedCostReversal, PurchaseLine, PurchaseReturn,
)


CENT = Decimal("0.01")
FOUR_DP = Decimal("0.0001")
TRANSIT_ACCOUNT = "1430"
PAYABLE_ACCOUNT = "2110"
COGS_ACCOUNT = "5100"


class LandedCostPostingError(ValueError):
    """A landed-cost post cannot be completed without violating valuation truth."""


def _q4(value):
    return quantize_half_up(Decimal(value), 4)


def _q2(value):
    return quantize_half_up(Decimal(value), 2)


def _jalali_year(day):
    from core.dates import gregorian_to_jalali
    return int(gregorian_to_jalali(day).split("/")[0])


def _base_currency():
    currency = Currency.objects.filter(is_base=True, is_active=True).first()
    if currency is None:
        raise LandedCostPostingError("An active base currency is required.")
    return currency


def _account(code):
    try:
        account = Account.objects.get(code=code)
    except Account.DoesNotExist as exc:
        raise LandedCostPostingError(f"Required account {code} is missing.") from exc
    if not account.is_active or not account.is_posting:
        raise LandedCostPostingError(f"Required account {code} is not postable.")
    return account


def _source_movement(line, *, lock=True):
    from .models import PurchaseDeliveryMode
    purchase = line.purchase
    if purchase.delivery_mode == PurchaseDeliveryMode.IN_TRANSIT:
        return None
    reference = f"{purchase.document_number}:LINE:{line.pk}"
    queryset = StockMovement.objects.filter(
        movement_type=MovementType.PURCHASE_RECEIPT,
        reference=reference, product_id=line.product_id,
        warehouse_id=purchase.warehouse_id,
    )
    if lock:
        queryset = queryset.select_for_update()
    rows = list(queryset)
    if len(rows) != 1:
        raise LandedCostPostingError(
            f"Purchase line {line.pk} must resolve to exactly one immutable receipt movement."
        )
    return rows[0]


def _lot_for(line):
    from goods_in_transit.models import GoodsInTransitLot
    try:
        return GoodsInTransitLot.objects.select_for_update().get(purchase_line=line)
    except GoodsInTransitLot.DoesNotExist as exc:
        raise LandedCostPostingError(
            f"Transit purchase line {line.pk} has no immutable Goods-in-Transit lot."
        ) from exc


def _posted_prior_allocations(line_ids):
    return list(LandedCostAllocation.objects.filter(
        purchase_line_id__in=line_ids,
        cost_document__status=LandedCostStatus.POSTED,
        cost_document__reversal__isnull=True,
    ).select_related("purchase_line", "cost_document__journal_entry").order_by(
        "cost_document__cost_date", "id"
    ))


def _loss_event_for_lot(lot):
    from goods_in_transit.models import TransitLossEvent
    return TransitLossEvent.objects.filter(lot=lot).exclude(
        valuation_status="REVERSED"
    ).order_by("id").first()


def _good_quantity_for_line(line, *, lot=None):
    """Return the safe denominator for capitalized direct costs.

    Without transit loss, the source purchase-line quantity is authoritative.
    A recorded transit loss blocks this path until its purchase-wide loss
    valuation replay is posted; after posting, the denominator is the
    reconciled good quantity (original minus confirmed loss), because the
    replay has already revalued prior sales, receipts, warehouse AVCO and
    transit assets with compensating journals.
    """
    from goods_in_transit.models import GoodsInTransitLot, TransitLossValuationStatus

    if lot is None:
        lot = GoodsInTransitLot.objects.filter(purchase_line_id=line.pk).first()
    if lot is None:
        return line.quantity
    if lot.original_quantity != line.quantity:
        raise LandedCostPostingError(
            f"Transit lot {lot.pk} original quantity does not match purchase line {line.pk}."
        )
    from .models import PurchaseReturn
    returned_quantity = sum(PurchaseReturn.objects.filter(
        transit_lot=lot, status="POSTED"
    ).values_list("quantity", flat=True))
    loss_event = _loss_event_for_lot(lot)
    if loss_event is None:
        return line.quantity - returned_quantity
    if loss_event.valuation_status != TransitLossValuationStatus.POSTED:
        raise LandedCostPostingError(
            f"Transit purchase line {line.pk} has confirmed loss events without "
            "a posted purchase-wide loss valuation replay; landed-cost posting is blocked."
        )
    good_quantity = loss_event.good_quantity
    expected_good_quantity = lot.original_quantity - returned_quantity - loss_event.quantity
    if good_quantity is None:
        good_quantity = expected_good_quantity
    if good_quantity <= 0 or good_quantity != expected_good_quantity:
        raise LandedCostPostingError(
            f"Transit lot {lot.pk} has an inconsistent posted loss/return valuation snapshot."
        )
    return good_quantity


def _posted_loss_line_ids(product_ids):
    """Loss-only lines are valuation layers even without a freight document."""
    from goods_in_transit.models import TransitLossEvent, TransitLossValuationStatus
    return set(TransitLossEvent.objects.filter(
        lot__product_id__in=product_ids, valuation_status=TransitLossValuationStatus.POSTED,
    ).values_list("lot__purchase_line_id", flat=True))


def _loss_delta_per_unit_afn(lot, loss_event):
    """Anchor replay to the frozen unit cost and count the original freight only once."""
    old_base = _q4(lot.unit_cost * lot.rate)
    booked_freight = _q4(loss_event.landed_pool_afn_at_valuation / loss_event.good_quantity)
    return loss_event.final_unit_cost_afn - old_base - booked_freight


def _extra_cost_map(lines, allocations, *, lock=True, denominator_by_line_id=None,
                    extra_delta_by_line_id=None):
    """Map immutable warehouse movement IDs to additional AFN/unit from posted costs.

    ``denominator_by_line_id`` / ``extra_delta_by_line_id`` let the transit-loss
    valuation replay build its own baseline/revised maps (denominator N, plus
    an explicit loss delta) without tripping the fail-closed loss guard.
    In normal use, a lot with a *posted* loss valuation automatically
    contributes its base-cost loss layer and its landed pool is divided by
    the good quantity.
    """
    from goods_in_transit.models import (
        GoodsInTransitLot, TransitReceipt, TransitLossValuationStatus,
    )
    from sales.models import SalesReturn, TransitSaleAllocation

    line_by_id = {line.pk: line for line in lines}
    per_line = defaultdict(lambda: Decimal("0"))
    for allocation in allocations:
        line = line_by_id.get(allocation.purchase_line_id)
        if line is None:
            continue
        # Sum the exact posted AFN layers first, then round once per unit.
        # Rounding each invoice separately can accumulate a false unit-cost
        # difference when several direct-cost documents target the same line.
        per_line[line.pk] += allocation.afn_amount

    denominator_by_line_id = denominator_by_line_id or {}
    extra_delta_by_line_id = extra_delta_by_line_id or {}
    extra = defaultdict(lambda: Decimal("0"))
    for line_id, line in line_by_id.items():
        allocated_afn = per_line.get(line_id, Decimal("0"))
        if line_id in denominator_by_line_id:
            denominator = Decimal(denominator_by_line_id[line_id])
        else:
            denominator = Decimal(_good_quantity_for_line(line))
        if allocated_afn and denominator <= 0:
            raise LandedCostPostingError("Cannot allocate freight without surviving units.")
        delta_per_unit = _q4(allocated_afn / denominator) if allocated_afn else Decimal("0")
        lot_for_loss = GoodsInTransitLot.objects.filter(purchase_line_id=line_id).first()
        if lot_for_loss is not None and line_id not in extra_delta_by_line_id:
            loss_event = _loss_event_for_lot(lot_for_loss)
            if loss_event is not None and loss_event.valuation_status == TransitLossValuationStatus.POSTED:
                delta_per_unit += _loss_delta_per_unit_afn(lot_for_loss, loss_event)
        delta_per_unit += Decimal(extra_delta_by_line_id.get(line_id, Decimal("0")))
        if not delta_per_unit:
            continue
        lot = lot_for_loss
        if lot is None:
            movement = _source_movement(line, lock=lock)
            extra[movement.pk] += delta_per_unit
            continue
        receipts = TransitReceipt.objects.filter(lot=lot).exclude(stock_movement__isnull=True).select_related("stock_movement")
        for receipt in receipts:
            # Only company-owned quantity creates a company inventory movement.
            if receipt.company_quantity:
                extra[receipt.stock_movement_id] += delta_per_unit
        sale_allocations = TransitSaleAllocation.objects.filter(transit_lot=lot).select_related("sale_line")
        for sale_allocation in sale_allocations:
            returns = SalesReturn.objects.filter(
                sale_line_id=sale_allocation.sale_line_id,
                return_movement__isnull=False,
            )
            for sales_return in returns:
                extra[sales_return.return_movement_id] += delta_per_unit
    return dict(extra)


def _movement_return_context(movement):
    """Resolve return source and financial return document without guessing."""
    from sales.models import SalesReturn

    inventory_return = InventoryReturn.objects.filter(
        return_movement=movement
    ).select_related("source_movement").first()
    sales_return = SalesReturn.objects.filter(
        Q(inventory_return__return_movement=movement) | Q(return_movement=movement)
    ).select_related("sale_line", "sale_line__sale", "cogs_journal").first()
    purchase_return = None
    if inventory_return is not None:
        purchase_return = PurchaseReturn.objects.filter(
            inventory_return=inventory_return
        ).select_related("journal_entry", "supplier").first()
    return inventory_return, sales_return, purchase_return


def _transfer_pairs(movements):
    groups = defaultdict(list)
    for movement in movements:
        if movement.movement_type in (MovementType.TRANSFER_IN, MovementType.TRANSFER_OUT):
            groups[(movement.reference, movement.movement_date)].append(movement)
    out_for_in = {}
    in_for_out = {}
    for key, rows in groups.items():
        outs = [m for m in rows if m.movement_type == MovementType.TRANSFER_OUT]
        ins = [m for m in rows if m.movement_type == MovementType.TRANSFER_IN]
        if len(outs) != 1 or len(ins) != 1 or outs[0].product_id != ins[0].product_id:
            raise LandedCostPostingError(
                f"Transfer {key[0]} does not have one unambiguous OUT/IN pair."
            )
        out_for_in[ins[0].pk] = outs[0]
        in_for_out[outs[0].pk] = ins[0]
    return out_for_in, in_for_out


def _simulate_product(product_id, baseline_extra_costs, revised_extra_costs, earliest_date, *, strict=True, allowed_negative_issue_ids=()):
    """Replay the existing 4dp AVCO rule without changing any posted movement."""
    movements = list(StockMovement.objects.filter(
        product_id=product_id
    ).select_related("warehouse", "currency").order_by("movement_date", "id"))
    if not movements:
        # A Transit lot may be sold or still owned entirely outside physical
        # warehouses. Its asset/COGS split is reconciled by Transit events below.
        return [], {}, {}, {}, {}, {}
    out_for_in, in_for_out = _transfer_pairs(movements)
    from sales.models import SalesReturn
    allowed_negative_issue_ids = set(allowed_negative_issue_ids)

    # The same event stream is replayed under the prior basis and the proposed basis.
    def replay(extra_unit_costs):
        state = {}  # warehouse_id -> [quantity, cost basis AFN]
        results = {}
        for movement in movements:
            wid = movement.warehouse_id
            qty, basis = state.get(wid, [0, Decimal("0")])
            signed = movement.quantity
            unit = movement.unit_cost_afn
            if strict and movement.is_temporary_cost and movement.movement_date >= earliest_date and movement.pk not in allowed_negative_issue_ids:
                raise LandedCostPostingError(
                    f"Movement {movement.reference} uses a temporary cost; late valuation is blocked until resolved."
                )
            if strict and movement.movement_type in (MovementType.ADJUSTMENT_OUT, MovementType.SHORTAGE) and movement.movement_date >= earliest_date:
                raise LandedCostPostingError(
                    f"Movement {movement.reference} has an unlinked expense/shortage valuation; resolve it before finalizing landed cost."
                )

            if movement.movement_type == MovementType.TRANSFER_IN:
                paired_out = out_for_in.get(movement.pk)
                if paired_out is None or paired_out.pk not in results:
                    raise LandedCostPostingError("Transfer-in precedes its paired transfer-out in Kardex order.")
                unit = results[paired_out.pk]["relief_unit"]
            elif movement.movement_type == MovementType.SALES_RETURN:
                inventory_return, sales_return, _purchase_return = _movement_return_context(movement)
                if inventory_return is not None:
                    source_id = inventory_return.source_movement_id
                    if source_id not in results:
                        raise LandedCostPostingError("Sales return source issue is not earlier in the valuation history.")
                    unit = results[source_id]["relief_unit"]
                elif sales_return is not None and sales_return.return_movement_id:
                    # Transit sale returns have no company issue movement; the virtual
                    # landed-cost layer is explicitly attached to this return movement.
                    unit = movement.unit_cost_afn
                else:
                    raise LandedCostPostingError(f"Sales return {movement.reference} has no traceable source.")

            if signed > 0:
                unit += extra_unit_costs.get(movement.pk, Decimal("0"))
                inbound_value = Decimal(signed) * unit
                if qty >= 0:
                    qty += signed
                    basis += inbound_value
                else:
                    qty += signed
                    if qty > 0:
                        basis = Decimal(qty) * unit
                    else:
                        basis = Decimal("0")
                relief = Decimal("0")
                relief_unit = unit
            else:
                if qty < 0 and strict and movement.pk not in allowed_negative_issue_ids:
                    raise LandedCostPostingError(
                        f"Product {product_id} has negative stock before {movement.reference}; valuation replay is ambiguous."
                    )
                taken = -signed
                if qty > 0:
                    average = _q4(basis / Decimal(qty))
                    relieved_qty = min(taken, qty)
                    relief = Decimal(relieved_qty) * average
                    relief_unit = average
                    basis -= relief
                    qty -= taken
                    if qty <= 0:
                        basis = Decimal("0")
                    elif basis < 0:
                        basis = Decimal("0")
                elif strict and movement.pk not in allowed_negative_issue_ids:
                    raise LandedCostPostingError(
                        f"Product {product_id} has an issue with no positive cost basis at {movement.reference}."
                    )
                else:
                    # A negative-stock issue is replayable only when an immutable
                    # receipt-allocation record proves which later receipt resolved it.
                    qty -= taken
                    basis = Decimal("0")
                    relief = Decimal("0")
                    relief_unit = movement.unit_cost_afn
                inbound_value = Decimal("0")
            if qty < 0 and strict and signed < 0 and movement.pk not in allowed_negative_issue_ids:
                raise LandedCostPostingError(
                    f"Product {product_id} becomes negative at {movement.reference}; late valuation is blocked."
                )
            state[wid] = [qty, basis]
            results[movement.pk] = {
                "quantity": qty, "basis": basis,
                "relief": relief, "relief_unit": relief_unit,
                "inbound": inbound_value, "unit": unit,
            }
        if strict and any(pair[0] < 0 for pair in state.values()):
            raise LandedCostPostingError(
                f"Product {product_id} still has unresolved negative stock after valuation replay."
            )
        return results, state

    baseline, baseline_state = replay(baseline_extra_costs)
    revised, revised_state = replay(revised_extra_costs)
    return movements, baseline, revised, baseline_state, revised_state, in_for_out


def _post_adjustment(*, document, adjustment_type, reference, movement,
                     debit_account, credit_account, amount, posting_day,
                     actor, party=None):
    signed = _q2(amount)
    if signed == 0:
        return None
    if abs(signed) <= 0:
        return None
    debit = debit_account if signed > 0 else credit_account
    credit = credit_account if signed > 0 else debit_account
    value = abs(signed)
    base = _base_currency()
    fingerprint_ref = str(reference)[:200]
    if adjustment_type in ("SALES_ISSUE", "SALES_RETURN"):
        # Several products or warehouses can share a commercial document.
        # Keep that reference on the journal and distinguish its stock legs.
        suffix = f":MOV:{movement.pk}"
        fingerprint_ref = f"{reference[:200 - len(suffix)]}{suffix}"
    existing = LandedCostValuationAdjustment.objects.filter(
        cost_document=document, source_reference=fingerprint_ref,
        adjustment_type=adjustment_type,
    ).first()
    if existing:
        if existing.amount_afn != value or existing.movement_id != getattr(movement, "pk", None):
            raise LandedCostPostingError("Existing valuation adjustment does not match the planned adjustment.")
        return existing
    link = getattr(movement, "pk", reference)
    if adjustment_type.startswith("CLAIM_"):
        # Several claims and their reversals can reprice the same movement.
        # Keep the complete event reference on the adjustment and its lines.
        link = hashlib.sha256(fingerprint_ref.encode()).hexdigest()[:24]
    number = next_document_number("JE", _jalali_year(posting_day))
    entry = post_journal(
        number=number, posting_date=posting_day,
        description=f"Landed-cost {adjustment_type.lower()} adjustment: {document.document_number}",
        lines=[
            {"account": debit, "debit": value, "reference": reference,
             "description": f"Landed cost {document.document_number}"},
            {"account": credit, "credit": value, "reference": reference,
             "description": f"Landed cost {document.document_number}"},
        ],
        source_type="LANDED_COST_VALUATION_ADJUSTMENT",
        source_id=f"{document.document_number}:{adjustment_type}:{link}",
        currency=base, rate=Decimal("1.0000"), rate_date=posting_day,
        created_by=actor,
        idempotency_key=f"landed-cost:{document.pk}:adjustment:{adjustment_type}:{link}",
    )
    if party is not None:
        attribute_journal_line(
            entry.lines.filter(account=debit).first() if debit == _account(PAYABLE_ACCOUNT)
            else entry.lines.filter(account=credit).first(),
            party=party, user=actor,
        )
    return LandedCostValuationAdjustment.objects.create(
        cost_document=document, source_reference=fingerprint_ref,
        adjustment_type=adjustment_type, movement=movement,
        amount_afn=value, journal_entry=entry,
    )


def _post_purchase_return_adjustment(*, document, reference, movement,
                                     warehouse, payable_party,
                                     inventory_delta, payable_delta,
                                     posting_day, actor):
    """Keep supplier claim at its source-receipt cost while AVCO inventory
    relief remains consistent with the Kardex. Any difference is an explicit
    COGS variance, never a silent mismatch between AP and inventory.
    """
    inventory_delta = _q2(inventory_delta)
    payable_delta = _q2(payable_delta)
    if inventory_delta == 0 and payable_delta == 0:
        return None
    inventory_account = resolve_warehouse_account(warehouse)
    payable = _account(PAYABLE_ACCOUNT)
    cogs = _account(COGS_ACCOUNT)
    lines = []
    if payable_delta > 0:
        lines.append({"account": payable, "debit": payable_delta, "reference": reference,
                      "description": "Landed-cost adjustment to supplier return claim"})
    elif payable_delta < 0:
        lines.append({"account": payable, "credit": abs(payable_delta), "reference": reference,
                      "description": "Reverse landed-cost adjustment to supplier return claim"})
    if inventory_delta > 0:
        lines.append({"account": inventory_account, "credit": inventory_delta, "reference": reference,
                      "description": "Remove adjusted AVCO from returned stock"})
    elif inventory_delta < 0:
        lines.append({"account": inventory_account, "debit": abs(inventory_delta), "reference": reference,
                      "description": "Reverse adjusted AVCO removal"})
    debit_total = sum((line.get("debit", Decimal("0")) for line in lines), Decimal("0"))
    credit_total = sum((line.get("credit", Decimal("0")) for line in lines), Decimal("0"))
    if debit_total > credit_total:
        lines.append({"account": cogs, "credit": debit_total - credit_total,
                      "reference": reference, "description": "Purchase-return cost variance"})
    elif credit_total > debit_total:
        lines.append({"account": cogs, "debit": credit_total - debit_total,
                      "reference": reference, "description": "Purchase-return cost variance"})
    if sum((line.get("debit", Decimal("0")) for line in lines), Decimal("0")) != sum(
        (line.get("credit", Decimal("0")) for line in lines), Decimal("0")
    ):
        raise LandedCostPostingError("Purchase-return adjustment journal failed to balance.")
    base = _base_currency()
    digest = hashlib.sha256(str(movement.pk).encode()).hexdigest()[:20]
    entry = post_journal(
        number=next_document_number("JE", _jalali_year(posting_day)),
        posting_date=posting_day,
        description=f"Landed-cost purchase-return adjustment: {document.document_number}",
        lines=lines, source_type="LANDED_COST_VALUATION_ADJUSTMENT",
        source_id=f"{document.document_number}:PURCHASE_RETURN:{digest}",
        currency=base, rate=Decimal("1.0000"), rate_date=posting_day,
        created_by=actor,
        idempotency_key=f"landed-cost:{document.pk}:adjustment:PURCHASE_RETURN:{movement.pk}",
    )
    payable_line = entry.lines.filter(account=payable).first()
    if payable_line is not None and payable_party is not None:
        attribute_journal_line(payable_line, party=payable_party, user=actor)
    return LandedCostValuationAdjustment.objects.create(
        cost_document=document, source_reference=reference[:200],
        adjustment_type="PURCHASE_RETURN", movement=movement,
        amount_afn=max(abs(inventory_delta), abs(payable_delta),
                       abs(inventory_delta - payable_delta)),
        journal_entry=entry,
    )


class _CostShares:
    """Allocate a posted AFN layer cumulatively, including zero-cent shares."""

    def __init__(self, total, units, *, used=0, released=Decimal("0.00")):
        if units <= 0 or not 0 <= used <= units or not 0 <= released <= total:
            raise LandedCostPostingError("Invalid Transit cost allocation history.")
        self.total = total
        self.units = units
        self.used = used
        self.released = released

    def take(self, quantity):
        if not quantity:
            return Decimal("0.00")
        if quantity < 0 or self.used + quantity > self.units:
            raise LandedCostPostingError("Transit cost exceeds the available good quantity.")
        self.used += quantity
        target = _q2(self.total * self.used / self.units)
        share = target - self.released
        if share < 0:
            raise LandedCostPostingError("Prior Transit cost credits exceed the cumulative entitlement.")
        self.released = target
        return share


def _net_credit(rows, code):
    """Count both directions, verifying each linked two-leg AFN journal."""
    lines = rows.order_by("pk", "journal_entry__lines__pk").values_list(
        "pk", "amount_afn", "adjustment_type", "journal_entry__status", "journal_entry__afn_total",
        "journal_entry__lines__account__code", "journal_entry__lines__debit", "journal_entry__lines__credit",
    )
    total = Decimal("0.00")
    for _, entries in groupby(lines, key=lambda row: row[0]):
        pair = list(entries)
        _, amount, kind, status, afn = pair[0][:5]
        legs = {row[5]: row[7] - row[6] for row in pair if row[5] is not None}
        if (status != "POSTED" or afn != amount or len(pair) != 2 or len(legs) != 2
                or abs(legs.get(code, 0)) != amount or sum(legs.values()) != 0
                or (kind in ("TRANSIT_SALE", "CLAIM_SALE") and COGS_ACCOUNT not in legs)
                or (not kind.startswith("CLAIM_") and legs[code] < 0)):
            raise LandedCostPostingError("Inconsistent Transit adjustment journal evidence.")
        total += legs[code]
    if total < 0:
        raise LandedCostPostingError("Transit cost corrections exceed the original release.")
    return total


def _validate_freight_source(document):
    source = document.journal_entry
    if (source is None or source.status != "POSTED" or source.reverses_id
            or source.source_type != "LANDED_COST" or source.source_id != document.document_number
            or source.currency_id != document.currency_id or source.rate != document.exchange_rate
            or source.rate_date != document.rate_date or source.posting_date != document.cost_date
            or source.total_debit != document.amount or source.total_credit != document.amount
            or source.afn_total != document.afn_amount):
        raise LandedCostPostingError("Inconsistent Transit freight source journal.")


def _receipt_layer_amount(layer, movement):
    return _net_credit(layer.valuation_adjustments.filter(
        adjustment_type__in=("TRANSIT_RECEIPT", "CLAIM_RECEIPT"), movement=movement,
    ), TRANSIT_ACCOUNT)


def _sale_layer_amount(layer, line_id):
    rows = layer.valuation_adjustments.filter(
        Q(adjustment_type="TRANSIT_SALE", source_reference=f"TRANSIT-SALE:{line_id}")
        | Q(adjustment_type="CLAIM_SALE", source_reference__startswith=f"SALE:{line_id}:")
    )
    return _net_credit(rows, TRANSIT_ACCOUNT)


def _return_layers(layer, movement_ids):
    return layer.valuation_adjustments.filter(
        adjustment_type__in=("SALES_RETURN", "CLAIM_RETURN"), movement_id__in=movement_ids,
    )


class _TransitCostPool(_CostShares):
    """Release one cost allocation from 1430 in cents under the lot lock.

    At invoice posting replay existing dispositions from zero. For subsequent
    trips the lot has already been decremented, so resume from linked credits
    and the quantity consumed before the new receipt or sale.
    """

    def __init__(self, allocation, lot, *, new_units=None):
        if new_units is not None:
            _validate_freight_source(allocation.cost_document)
        units = _good_quantity_for_line(allocation.purchase_line, lot=lot)
        used = 0 if new_units is None else units - lot.remaining_quantity - new_units
        released = self._prior_credits(allocation, lot) if used > 0 else Decimal("0.00")
        super().__init__(allocation.afn_amount, units, used=used, released=released)

    @staticmethod
    def _prior_credits(allocation, lot):
        from sales.models import NegativeCOGSReceiptAllocation

        movements = lot.receipts.exclude(stock_movement_id=None).values_list("stock_movement_id", flat=True)
        sales = [f"TRANSIT-SALE:{pk}" for pk in lot.sale_allocations.values_list("sale_line_id", flat=True)]
        links = NegativeCOGSReceiptAllocation.objects.filter(receipt_movement_id__in=movements)
        resolved = [f"{ref}:NEGATIVE-RECEIPT:{pk}"[:200] for ref, pk in links.values_list(
            "obligation__movement__reference", "receipt_movement_id")]
        # One invoice can cover several lots. Never use the document-wide or
        # account-wide balance as the amount already credited for this line.
        rows = allocation.cost_document.valuation_adjustments.filter(
            Q(adjustment_type="TRANSIT_RECEIPT", movement_id__in=movements)
            | Q(adjustment_type="TRANSIT_SALE", source_reference__in=sales)
            | Q(adjustment_type="NEGATIVE_COGS_OBLIGATION", source_reference__in=resolved)
            | Q(adjustment_type="CLAIM_RECEIPT", movement_id__in=movements)
            | Q(adjustment_type="CLAIM_SALE", source_reference__contains=f":LOT:{lot.pk}:")
            | Q(adjustment_type="CLAIM_NEGATIVE", source_reference__startswith=f"LOT:{lot.pk}:")
        )
        return _net_credit(rows, TRANSIT_ACCOUNT)


def _issue_adjustment_type(movement):
    """Trace an issue to its posted sale or its linked return reversal."""
    from sales.models import SalesReturnReversal, SalesReturnStatus

    reversal = SalesReturnReversal.objects.filter(inventory_movement=movement).select_related(
        "sales_return", "sales_return__return_movement", "cogs_reversal_journal"
    ).first()
    if reversal is not None:
        returned = reversal.sales_return
        source = (returned.inventory_return.return_movement if returned.inventory_return_id
                  else returned.return_movement)
        journal = reversal.cogs_reversal_journal
        if (returned.status != SalesReturnStatus.REVERSED or not source
                or source.product_id != movement.product_id or source.warehouse_id != movement.warehouse_id
                or source.quantity != -movement.quantity or returned.quantity != source.quantity
                or journal.status != "POSTED" or journal.reverses_id != returned.cogs_journal_id
                or journal.source_type != "SALES_RETURN_COGS" or journal.source_id != returned.document_number):
            raise LandedCostPostingError("Missing or inconsistent Transit return reversal evidence.")
        return "SALES_RETURN_REVERSAL"

    # A different line of the same invoice, or a reversal of the original
    # entry, cannot prove this issue. Legacy checks have no allocation.
    allocation = getattr(movement, "sale_line_allocation", None)
    if allocation is not None:
        entry = allocation.cogs_journal
        line = allocation.sale_line
        source_id = f"{line.sale.document_number}:LINE:{line.pk}:WH:{movement.warehouse_id}"
        amount = cogs(-movement.quantity, movement.unit_cost_afn)
        if (entry is None or entry.status != "POSTED" or entry.reverses_id
                or entry.source_type != "SALES_COGS" or entry.source_id != source_id
                or entry.afn_total != amount or not entry.currency_id or not entry.currency.is_base
                or line.product_id != movement.product_id or line.sale.document_number != movement.reference
                or allocation.warehouse_id != movement.warehouse_id or allocation.quantity != -movement.quantity
                or allocation.inventory_account_id != resolve_warehouse_account(movement.warehouse).pk
                or not entry.lines.filter(account__code=COGS_ACCOUNT, debit=amount).exists()
                or not entry.lines.filter(account_id=allocation.inventory_account_id, credit=amount).exists()):
            raise LandedCostPostingError("Sales issue has inconsistent warehouse COGS evidence.")
        return "SALES_ISSUE"
    if JournalEntry.objects.filter(
        source_id=movement.reference, source_type="SALES_COGS", status="POSTED", reverses__isnull=True,
    ).exists():
        return "SALES_ISSUE"
    raise LandedCostPostingError(f"Sales issue {movement.reference} has no matching posted COGS journal.")


def _returned_shares(sale, amount):
    """A late invoice must return the actual share assigned to this sale."""
    from sales.models import SalesReturnStatus

    pool = _CostShares(amount, sale.quantity)
    returns = sale.sale_line.sales_returns.filter(
        status=SalesReturnStatus.POSTED, return_movement__isnull=False,
    ).order_by("return_movement_id").values_list("return_movement_id", "quantity")
    return {movement_id: pool.take(units) for movement_id, units in returns}


class _WarehouseFreight:
    """Unspent AFN from one invoice, for one product and warehouse stock cycle."""

    def __init__(self):
        self.balance = Decimal("0.00")
        self.fraction = Decimal("0")

    def receive(self, amount):
        if amount < 0:
            raise LandedCostPostingError("Negative inbound freight allocation.")
        self.balance += amount

    def reverse_return(self, amount, remaining):
        # The reversal cancels the exact return journal, even in mixed stock.
        if amount > self.balance or (remaining <= 0 and amount != self.balance):
            raise LandedCostPostingError("Cannot restore the original customer return freight.")
        self.balance -= amount
        if remaining <= 0:
            self.fraction = Decimal("0")

    def issue(self, before, after):
        # AVCO remains the sole source of unrounded relief. Carry the fraction
        # between outflows instead of rounding each sale in isolation.
        if after["quantity"] <= 0:
            amount = self.balance
            self.fraction = Decimal("0")
        else:
            exact = self.fraction + after["relief"] - before["relief"]
            # A per-unit rate can round up even when this receipt was assigned
            # zero cents. Never draw against goods in transit or another store.
            amount = min(self.balance, max(Decimal("0.00"), _q2(exact)))
            # A small sale can leave the prior rounding advance only partly
            # recovered. Keep that negative fraction for the following sale.
            self.fraction = min(exact, self.balance) - amount
        self.balance -= amount
        return amount


def _check_freight_postings(document, initial, expected):
    """Compare each destination to linked AFN journals, never to a global account balance."""
    _validate_freight_source(document)
    actual = defaultdict(Decimal, initial)
    entries = document.valuation_adjustments.values_list(
        "amount_afn", "journal_entry__afn_total", "journal_entry__status", "journal_entry__currency__is_base",
        "journal_entry__lines__account_id", "journal_entry__lines__debit", "journal_entry__lines__credit",
    )
    for amount, total, status, base, account_id, debit, credit in entries:
        if amount != total or status != "POSTED" or not base or account_id is None:
            raise LandedCostPostingError("Landed cost has inconsistent adjustment evidence.")
        actual[account_id] += debit - credit
    if (sum(expected.values()) != document.afn_amount
            or any(actual[pk] != expected[pk] for pk in actual.keys() | expected.keys())):
        raise LandedCostPostingError("Landed-cost postings do not reconcile to their AFN destinations.")


@transaction.atomic
def post_landed_cost(*, cost_document, user=None):
    """Post one landed-cost invoice and all traceable AFN valuation adjustments.

    The document cost date is also the posting date and must be in an open
    fiscal period. Exact retries return the already-posted document. Posted
    purchase/movement/journal snapshots are never rewritten.
    """
    document_id = getattr(cost_document, "pk", cost_document)
    # Read the journal only after locking the document. A concurrent retry
    # can wait on a draft, then see the committed journal_id on the row
    # while a joined journal would still come from the pre-lock snapshot.
    document = LandedCostDocument.objects.select_for_update(of=("self",)).select_related(
        "currency", "payee"
    ).get(pk=document_id)
    if document.status == LandedCostStatus.POSTED:
        if document.journal_entry_id is None:
            raise LandedCostPostingError("Posted landed-cost document has no source journal.")
        if LandedCostReversal.objects.filter(cost_document=document).exists():
            raise LandedCostPostingError("This landed-cost document has already been reversed.")
        _validate_freight_source(document)
        return document
    actor = user or document.created_by
    if actor is not None and not getattr(actor, "is_authenticated", False):
        raise LandedCostPostingError("Authenticated user required.")
    day = document.cost_date
    assert_posting_date_open(day)
    allocations = list(document.allocations.select_related(
        "purchase_line", "purchase_line__purchase", "purchase_line__purchase__warehouse",
        "purchase_line__purchase__currency", "purchase_line__product",
    ).order_by("id"))
    if not allocations:
        raise LandedCostPostingError("A landed-cost document must have allocations.")
    if sum((row.amount for row in allocations), Decimal("0.00")) != document.amount:
        raise LandedCostPostingError("Transaction-currency allocations do not reconcile to the cost document.")
    if sum((row.afn_amount for row in allocations), Decimal("0.00")) != document.afn_amount:
        raise LandedCostPostingError("AFN allocations do not reconcile to the cost document.")

    lines = []
    seen = set()
    for row in allocations:
        line = row.purchase_line
        purchase = line.purchase
        if purchase.status != "POSTED":
            raise LandedCostPostingError(f"Source purchase {purchase.document_number} is not posted.")
        if day < purchase.purchase_date:
            raise LandedCostPostingError("Cost date cannot precede its source purchase.")
        if line.pk not in seen:
            seen.add(line.pk)
            lines.append(line)
    # Lock all source rows in stable primary-key order before reading the
    # prior posted cost layers. This serializes two cost documents targeting
    # the same purchase line and prevents a stale AVCO baseline on retry.
    lines.sort(key=lambda line: line.pk)
    earliest_by_product = {}
    source_movements = {}
    transit_lots = {}
    from goods_in_transit.models import TransitReceipt
    from sales.models import SalesReturn, TransitSaleAllocation
    for line in lines:
        purchase = line.purchase
        if purchase.delivery_mode == "IN_TRANSIT":
            lot = _lot_for(line)
            transit_lots[line.pk] = lot
            has_company_receipt = TransitReceipt.objects.filter(
                lot=lot, company_quantity__gt=0, stock_movement__isnull=False
            ).exists()
            transit_sale_line_ids = TransitSaleAllocation.objects.filter(
                transit_lot=lot
            ).values_list("sale_line_id", flat=True)
            has_transit_return = SalesReturn.objects.filter(
                sale_line_id__in=transit_sale_line_ids,
                return_movement__isnull=False,
            ).exists()
            # An unreceived Transit lot has no warehouse AVCO layer yet. Its
            # remaining asset and in-transit sales are reconciled separately;
            # replay warehouse Kardex only after a company receipt or physical
            # Transit return movement exists.
            if not (has_company_receipt or has_transit_return):
                continue
            earliest = lot.ownership_date
        else:
            source = _source_movement(line)
            source_movements[line.pk] = source
            earliest = source.movement_date
        current = earliest_by_product.get(line.product_id)
        earliest_by_product[line.product_id] = min(current, earliest) if current else earliest

    line_ids = [line.pk for line in lines]
    product_ids = sorted(earliest_by_product)
    # Serialize cost finalization by product, not only by purchase line: two
    # invoices for different receipts of the same product both affect AVCO.
    if lines:
        product_model = type(lines[0].product)
        list(product_model.objects.select_for_update().filter(
            pk__in=product_ids
        ).order_by("pk").values_list("pk", flat=True))

    from goods_in_transit.valuation import transit_base_evidence
    for lot in transit_lots.values():
        # Loss has its own adjustment journals, outside the invoice credits.
        # Reconcile against the quantity just before that loss was posted.
        loss = _loss_event_for_lot(lot)
        remaining = lot.remaining_quantity + (loss.quantity if loss else 0)
        try:
            transit_base_evidence(lot, remaining_quantity=remaining)
        except ValueError as exc:
            raise LandedCostPostingError(str(exc)) from exc

    # The baseline must include every posted cost layer for each affected
    # product, including costs attached to earlier/different purchase lines.
    # Otherwise a second late cost would replay AVCO without the first layer
    # and calculate the wrong marginal COGS/inventory/transfer adjustments.
    prior = list(LandedCostAllocation.objects.filter(
        purchase_line__product_id__in=product_ids,
        cost_document__status=LandedCostStatus.POSTED,
        cost_document__reversal__isnull=True,
    ).select_related("purchase_line", "cost_document").order_by(
        "cost_document__cost_date", "id"
    ))
    valuation_line_ids = {row.purchase_line_id for row in prior} | set(line_ids) | _posted_loss_line_ids(product_ids)
    valuation_lines = list(PurchaseLine.objects.filter(
        pk__in=valuation_line_ids
    ).select_related(
        "purchase", "purchase__warehouse", "purchase__currency", "product"
    ).order_by("pk"))
    # Prior layers form the baseline; this document is the only delta.
    baseline_extra = _extra_cost_map(valuation_lines, prior)
    revised_extra = _extra_cost_map(valuation_lines, prior + allocations)

    # Build one replay per affected product, sharing the complete chronology
    # so AVCO effects continue through warehouse transfers and sales returns.
    from sales.models import NegativeCOGSReceiptAllocation

    product_results = {}
    for product_id in sorted(earliest_by_product):
        # Negative-stock issue rows are replayable only when a persisted
        # receipt-allocation record proves which later receipt resolved them.
        allowed_negative_issue_ids = set(
            NegativeCOGSReceiptAllocation.objects.filter(
                obligation__product_id=product_id,
                receipt_movement__product_id=product_id,
            ).values_list("obligation__movement_id", flat=True)
        )
        product_results[product_id] = _simulate_product(
            product_id, baseline_extra, revised_extra, earliest_by_product[product_id],
            allowed_negative_issue_ids=allowed_negative_issue_ids,
        )
    # Invoice posting: capitalize full cost before reallocation. The subsequent
    # adjustment journals move the sold/returned/transferred portions out of
    # this initial asset debit; the remainder stays in inventory / 1430.
    payable = _account(PAYABLE_ACCOUNT)
    invoice_lines = []
    initial_assets = defaultdict(Decimal)
    expected = defaultdict(Decimal)
    inbound = {}
    for row in allocations:
        line = row.purchase_line
        purchase = line.purchase
        if purchase.delivery_mode == "IN_TRANSIT":
            inventory_account = _account(TRANSIT_ACCOUNT)
        else:
            inventory_account = resolve_warehouse_account(purchase.warehouse)
            inbound[source_movements[line.pk].pk] = row.afn_amount
        # Bills may be in different currencies. The allocation already
        # contains the frozen AFN share of the original invoice.
        initial_assets[inventory_account.pk] += row.afn_amount
        invoice_lines.append({
            "account": inventory_account, "debit": row.amount,
            "reference": f"{document.document_number}:LINE:{line.pk}",
            "description": f"Capitalized {document.category.lower()} for {purchase.document_number}",
        })
    invoice_lines.append({
        "account": payable, "credit": document.amount,
        "reference": document.document_number,
        "description": f"Payable for landed cost {document.document_number}",
    })
    journal = post_journal(
        number=next_document_number("JE", _jalali_year(day)),
        posting_date=day,
        description=f"Landed cost {document.document_number}: {document.description or document.category}",
        lines=invoice_lines, source_type="LANDED_COST",
        source_id=document.document_number, currency=document.currency,
        rate=document.exchange_rate, rate_date=document.rate_date,
        created_by=actor,
        idempotency_key=f"landed-cost:{document.pk}:source-journal",
    )
    attribute_journal_line(
        journal.lines.get(account=payable), party=document.payee, user=actor
    )
    document.journal_entry = journal
    document.status = LandedCostStatus.POSTED
    document.posted_at = timezone.now()
    document.save(update_fields=["journal_entry", "status", "posted_at"])

    # Transit allocations: invoice source is Dr 1430. Reclass cost for goods
    # already physically received; sold-in-transit goods go directly to COGS.
    transit_issues = {}
    transit_sale_delta = Decimal("0.00")
    transit_remaining_delta = Decimal("0.00")
    transit_negative_cogs_delta = Decimal("0.00")
    from goods_in_transit.models import TransitReceipt
    from sales.models import NegativeCOGSReceiptAllocation, SalesReturnStatus, TransitSaleAllocation
    for row in allocations:
        line = row.purchase_line
        if line.pk not in transit_lots:
            continue
        lot = transit_lots[line.pk]
        pool = _TransitCostPool(row, lot)
        receipts = list(TransitReceipt.objects.filter(
            lot=lot, company_quantity__gt=0, stock_movement__isnull=False
        ).select_related("stock_movement", "warehouse").order_by("id"))
        resolved_by_obligation = defaultdict(int)
        resolved_by_receipt = {}
        for receipt in receipts:
            links = list(NegativeCOGSReceiptAllocation.objects.filter(
                receipt_movement=receipt.stock_movement
            ).select_related("obligation", "obligation__movement").order_by("id"))
            consumed = sum(link.quantity for link in links)
            if consumed > receipt.company_quantity:
                raise LandedCostPostingError(
                    f"Transit receipt {receipt.stock_movement.reference} resolves more negative stock than its company quantity."
                )
            resolved_by_receipt[receipt.pk] = consumed
            for link in links:
                resolved_by_obligation[link.obligation_id] += link.quantity
        for receipt in receipts:
            remaining_company_qty = receipt.company_quantity - resolved_by_receipt[receipt.pk]
            value = pool.take(remaining_company_qty)
            inbound[receipt.stock_movement_id] = value
            _post_adjustment(
                document=document, adjustment_type="TRANSIT_RECEIPT",
                reference=receipt.stock_movement.reference,
                movement=receipt.stock_movement,
                debit_account=resolve_warehouse_account(receipt.warehouse),
                credit_account=_account(TRANSIT_ACCOUNT), amount=value,
                posting_day=day, actor=actor,
            )
        for obligation_id, resolved_quantity in sorted(resolved_by_obligation.items()):
            link = next(
                link for receipt in receipts
                for link in NegativeCOGSReceiptAllocation.objects.filter(
                    receipt_movement=receipt.stock_movement,
                    obligation_id=obligation_id,
                ).select_related("obligation", "obligation__movement", "obligation__warehouse")
            )
            amount = pool.take(resolved_quantity)
            if amount:
                reference = f"{link.obligation.movement.reference}:NEGATIVE-RECEIPT:{link.receipt_movement_id}"
                _post_adjustment(
                    document=document, adjustment_type="NEGATIVE_COGS_OBLIGATION",
                    reference=reference, movement=link.obligation.movement,
                    debit_account=_account(COGS_ACCOUNT),
                    credit_account=_account(TRANSIT_ACCOUNT), amount=amount,
                    posting_day=day, actor=actor,
                )
                transit_negative_cogs_delta += amount
        for sale_allocation in TransitSaleAllocation.objects.filter(
            transit_lot=lot
        ).select_related("sale_line", "cogs_journal").order_by("pk"):
            value = pool.take(sale_allocation.quantity)
            transit_sale_delta += value
            transit_issues[sale_allocation.sale_line_id] = _CostShares(value, sale_allocation.quantity)
            _post_adjustment(
                document=document, adjustment_type="TRANSIT_SALE",
                reference=f"TRANSIT-SALE:{sale_allocation.sale_line_id}",
                movement=None, debit_account=_account(COGS_ACCOUNT),
                credit_account=_account(TRANSIT_ACCOUNT), amount=value,
                posting_day=day, actor=actor,
            )

        if pool.used + lot.remaining_quantity != pool.units:
            raise LandedCostPostingError("Transit cost dispositions do not reconcile with the lot.")
        if _TransitCostPool._prior_credits(row, lot) != pool.released:
            raise LandedCostPostingError("Transit freight journals do not match this lot's released amount.")
        transit_remaining_delta += pool.total - pool.released

    cogs_delta = transit_negative_cogs_delta + transit_sale_delta
    purchase_return_delta = Decimal("0.00")

    # A purchase receipt may resolve a sale that was already posted against a
    # manually entered temporary cost. The receipt allocation ledger preserves
    # that source relationship even when the original receipt needed no COGS
    # correction; a later landed cost must therefore flow to that prior COGS.
    for row in allocations:
        line = row.purchase_line
        source = source_movements.get(line.pk)
        if source is None:
            continue
        resolved_cost = _CostShares(row.afn_amount, _good_quantity_for_line(line))
        for resolved in NegativeCOGSReceiptAllocation.objects.filter(
            receipt_movement=source
        ).select_related("obligation", "obligation__movement", "obligation__warehouse", "obligation__sale_allocation").order_by("id"):
            obligation = resolved.obligation
            _has_original_cogs = JournalEntry.objects.filter(
                source_type="SALES_COGS", source_id=obligation.movement.reference
            ).exists() or (
                obligation.sale_allocation_id is not None
                and obligation.sale_allocation.cogs_journal_id is not None
            ) or JournalEntry.objects.filter(
                source_type="SALES_COGS",
                source_id__startswith=f"{obligation.movement.reference}:LINE:",
            ).exists()
            if not _has_original_cogs:
                raise LandedCostPostingError(
                    f"Negative-COGS obligation {obligation.pk} has no original posted COGS journal."
                )
            amount = resolved_cost.take(resolved.quantity)
            inbound[source.pk] -= amount
            if amount <= 0:
                continue
            _post_adjustment(
                document=document, adjustment_type="NEGATIVE_COGS_OBLIGATION",
                reference=obligation.movement.reference,
                movement=obligation.movement,
                debit_account=_account(COGS_ACCOUNT),
                credit_account=resolve_warehouse_account(obligation.warehouse),
                amount=amount, posting_day=day, actor=actor,
            )
            cogs_delta += amount

    for product_id, result in product_results.items():
        movements, baseline, revised, _, _, in_for_out = result
        earliest = earliest_by_product[product_id]
        warehouses = defaultdict(_WarehouseFreight)
        issues = {}
        reversed_returns = {}
        for movement in movements:
            if movement.movement_date < earliest:
                continue
            pk = movement.pk
            stock = warehouses[movement.warehouse]
            if pk in inbound:
                stock.receive(inbound.pop(pk))
            if pk in reversed_returns:
                delta = reversed_returns.pop(pk)
                stock.reverse_return(delta, revised[pk]["quantity"])
            elif movement.movement_type in (
                MovementType.SALES_ISSUE, MovementType.TRANSFER_OUT, MovementType.PURCHASE_RETURN,
            ):
                delta = stock.issue(baseline[pk], revised[pk])
                if movement.movement_type == MovementType.SALES_ISSUE:
                    issues[pk] = _CostShares(delta, -movement.quantity)
            elif movement.movement_type == MovementType.SALES_RETURN:
                inventory_return, sales_return, _ = _movement_return_context(movement)
                if inventory_return is not None:
                    share = issues.get(inventory_return.source_movement_id)
                else:
                    share = transit_issues.get(sales_return.sale_line_id)
                if share is None or not share.total:
                    continue
                if sales_return is None:
                    raise LandedCostPostingError(
                        f"Sales return {movement.reference} has no posted commercial return."
                    )
                journal = sales_return.cogs_journal
                if (journal.source_type != "SALES_RETURN_COGS" or journal.source_id != sales_return.document_number
                        or journal.status != sales_return.status or journal.reverses_id
                        or sales_return.quantity != movement.quantity):
                    raise LandedCostPostingError("Inconsistent sales return COGS evidence.")
                if sales_return.status == SalesReturnStatus.REVERSED:
                    # A cancelled pair restores its own journal without using
                    # any of the units available to a replacement return.
                    reversal = getattr(sales_return, "reversal", None)
                    if not reversal:
                        raise LandedCostPostingError("Missing customer return reversal evidence.")
                    delta = _CostShares(share.total, share.units).take(movement.quantity)
                    reversed_returns[reversal.inventory_movement_id] = delta
                else:
                    delta = share.take(movement.quantity)
                stock.receive(delta)
            else:
                continue
            if not delta and movement.movement_type != MovementType.PURCHASE_RETURN:
                continue
            if movement.movement_type == MovementType.SALES_ISSUE:
                if not Account.objects.filter(code=COGS_ACCOUNT, is_active=True, is_posting=True).exists():
                    raise LandedCostPostingError("COGS account 5100 is unavailable.")
                _post_adjustment(
                    document=document, adjustment_type=_issue_adjustment_type(movement),
                    reference=movement.reference, movement=movement,
                    debit_account=_account(COGS_ACCOUNT),
                    credit_account=resolve_warehouse_account(movement.warehouse),
                    amount=delta, posting_day=day, actor=actor,
                )
                cogs_delta += delta
            elif movement.movement_type == MovementType.TRANSFER_OUT:
                transfer_in = in_for_out.get(movement.pk)
                if transfer_in is None:
                    raise LandedCostPostingError("Transfer-out has no paired transfer-in.")
                inbound[transfer_in.pk] = delta
                _post_adjustment(
                    document=document, adjustment_type="WAREHOUSE_TRANSFER",
                    reference=movement.reference, movement=movement,
                    debit_account=resolve_warehouse_account(transfer_in.warehouse),
                    credit_account=resolve_warehouse_account(movement.warehouse),
                    amount=delta, posting_day=day, actor=actor,
                )
            elif movement.movement_type == MovementType.PURCHASE_RETURN:
                inventory_return, _sales_return, purchase_return = _movement_return_context(movement)
                if not delta and (inventory_return is None or inventory_return.source_movement_id not in revised_extra):
                    continue
                if inventory_return is None or purchase_return is None:
                    raise LandedCostPostingError(
                        f"Purchase return {movement.reference} has no posted supplier-claim document."
                    )
                source_result_before = baseline.get(inventory_return.source_movement_id)
                source_result_after = revised.get(inventory_return.source_movement_id)
                if source_result_before is None or source_result_after is None:
                    raise LandedCostPostingError("Purchase-return source receipt is missing from valuation replay.")
                source_unit_delta = source_result_after["unit"] - source_result_before["unit"]
                payable_delta = _q2(source_unit_delta * Decimal(abs(movement.quantity)))
                _post_purchase_return_adjustment(
                    document=document, reference=movement.reference,
                    movement=movement, warehouse=movement.warehouse,
                    payable_party=purchase_return.supplier,
                    inventory_delta=delta, payable_delta=payable_delta,
                    posting_day=day, actor=actor,
                )
                purchase_return_delta += payable_delta
                cogs_delta += delta - payable_delta
            elif movement.movement_type == MovementType.SALES_RETURN:
                _post_adjustment(
                    document=document, adjustment_type="SALES_RETURN",
                    reference=movement.reference, movement=movement,
                    debit_account=resolve_warehouse_account(movement.warehouse),
                    credit_account=_account(COGS_ACCOUNT),
                    amount=delta, posting_day=day, actor=actor,
                )
                cogs_delta -= delta

        if reversed_returns:
            raise LandedCostPostingError("Missing reversal movement in the landed-cost replay.")
        for warehouse, stock in warehouses.items():
            if stock.balance:
                expected[resolve_warehouse_account(warehouse).pk] += stock.balance

    if inbound:
        raise LandedCostPostingError("Missing stock movement in the landed-cost replay.")
    if transit_remaining_delta:
        expected[_account(TRANSIT_ACCOUNT).pk] += transit_remaining_delta
    if cogs_delta:
        expected[_account(COGS_ACCOUNT).pk] += cogs_delta
    expected[payable.pk] += purchase_return_delta
    _check_freight_postings(document, initial_assets, expected)

    record_audit_event(
        user=actor, action=AuditAction.POST, entity="LandedCostDocument",
        entity_id=document.pk, reference=document.document_number,
        previous_state={"status": LandedCostStatus.DRAFT},
        new_state={
            "status": LandedCostStatus.POSTED,
            "journal_entry_id": journal.pk,
            "adjustment_ids": list(document.valuation_adjustments.order_by("id").values_list("pk", flat=True)),
            "afn_amount": str(document.afn_amount),
            "valuation_adjustment_count": document.valuation_adjustments.count(),
        },
        reason="",
    )
    return document



def effective_avco_for_product_warehouse(product, warehouse):
    state = effective_valuation_for_product_warehouse(product, warehouse)
    if state is None:
        return False, None
    quantity, basis = state
    return True, _q4(basis / Decimal(quantity)) if quantity > 0 else None


def effective_valuation_for_product_warehouse(product, warehouse):
    """Return replayed quantity and basis when posted landed-cost layers exist."""
    product_id = getattr(product, "pk", product)
    warehouse_id = getattr(warehouse, "pk", warehouse)
    allocations = list(LandedCostAllocation.objects.filter(
        purchase_line__product_id=product_id,
        cost_document__status=LandedCostStatus.POSTED,
        cost_document__reversal__isnull=True,
    ).select_related("purchase_line", "purchase_line__purchase").order_by(
        "cost_document__cost_date", "id"
    ))
    line_ids = sorted({row.purchase_line_id for row in allocations} | _posted_loss_line_ids([product_id]))
    if not line_ids:
        return None
    lines = list(PurchaseLine.objects.filter(pk__in=line_ids).select_related(
        "purchase", "purchase__warehouse", "product"
    ))
    line_map = {line.pk: line for line in lines}
    allocations = [row for row in allocations if row.purchase_line_id in line_map]
    extra = _extra_cost_map(lines, allocations, lock=False)
    dates = []
    from .models import PurchaseDeliveryMode
    for line in lines:
        if line.purchase.delivery_mode == PurchaseDeliveryMode.IN_TRANSIT:
            lot = _lot_for_read(line)
            dates.append(lot.ownership_date)
        else:
            movement = _source_movement(line, lock=False)
            dates.append(movement.movement_date)
    if not dates:
        return 0, Decimal("0")
    movements, _baseline, revised, _before, final_state, _pairs = _simulate_product(
        product_id, extra, extra, min(dates), strict=False
    )
    return tuple(final_state.get(warehouse_id, (0, Decimal("0"))))


def _lot_for_read(line):
    from goods_in_transit.models import GoodsInTransitLot
    return GoodsInTransitLot.objects.get(purchase_line=line)


@transaction.atomic
def post_transit_receipt_landed_cost_adjustments(*, lot, receipt, user=None):
    """Reclass already-posted landed costs when Transit goods arrive later."""
    if not receipt.company_quantity or receipt.stock_movement_id is None:
        return []
    from sales.models import NegativeCOGSReceiptAllocation

    created = []
    links = list(NegativeCOGSReceiptAllocation.objects.filter(
        receipt_movement_id=receipt.stock_movement_id
    ).select_related("obligation", "obligation__movement").order_by("id"))
    consumed_quantity = sum(link.quantity for link in links)
    if consumed_quantity > receipt.company_quantity:
        raise LandedCostPostingError(
            f"Transit receipt {receipt.stock_movement.reference} resolves more negative stock than its company quantity."
        )
    remaining_company_quantity = receipt.company_quantity - consumed_quantity
    for allocation in LandedCostAllocation.objects.filter(
        purchase_line_id=lot.purchase_line_id,
        cost_document__status=LandedCostStatus.POSTED,
        cost_document__reversal__isnull=True,
    ).select_related("purchase_line", "cost_document__journal_entry").order_by("cost_document__cost_date", "id"):
        pool = _TransitCostPool(allocation, lot, new_units=receipt.company_quantity)
        amount = pool.take(remaining_company_quantity)
        if amount:
            row = _post_adjustment(
                document=allocation.cost_document,
                adjustment_type="TRANSIT_RECEIPT",
                reference=receipt.stock_movement.reference,
                movement=receipt.stock_movement,
                debit_account=resolve_warehouse_account(receipt.warehouse),
                credit_account=_account(TRANSIT_ACCOUNT),
                amount=amount, posting_day=receipt.receipt_date, actor=user,
            )
            if row is not None:
                created.append(row)
        for link in links:
            negative_amount = pool.take(link.quantity)
            if not negative_amount:
                continue
            reference = f"{link.obligation.movement.reference}:NEGATIVE-RECEIPT:{receipt.stock_movement_id}"
            row = _post_adjustment(
                document=allocation.cost_document,
                adjustment_type="NEGATIVE_COGS_OBLIGATION",
                reference=reference,
                movement=link.obligation.movement,
                debit_account=_account(COGS_ACCOUNT),
                credit_account=_account(TRANSIT_ACCOUNT),
                amount=negative_amount, posting_day=receipt.receipt_date, actor=user,
            )
            if row is not None:
                created.append(row)
    return created


@transaction.atomic
def post_transit_sale_landed_cost_adjustments(*, lot, sale_allocation, posting_date, user=None):
    """Recognize posted landed costs in COGS for a later Transit sale."""
    created = []
    for allocation in LandedCostAllocation.objects.filter(
        purchase_line_id=lot.purchase_line_id,
        cost_document__status=LandedCostStatus.POSTED,
        cost_document__reversal__isnull=True,
    ).select_related("purchase_line", "cost_document__journal_entry").order_by("cost_document__cost_date", "id"):
        pool = _TransitCostPool(allocation, lot, new_units=sale_allocation.quantity)
        amount = pool.take(sale_allocation.quantity)
        if not amount:
            continue
        row = _post_adjustment(
            document=allocation.cost_document,
            adjustment_type="TRANSIT_SALE",
            reference=f"TRANSIT-SALE:{sale_allocation.sale_line_id}",
            movement=None,
            debit_account=_account(COGS_ACCOUNT),
            credit_account=_account(TRANSIT_ACCOUNT),
            amount=amount, posting_day=posting_date, actor=user,
        )
        if row is not None:
            created.append(row)
    return created


def _active_transit_layers(lot):
    """Yield each live journal owner and its immutable adjustment writer."""
    from goods_in_transit.models import TransitLossValuationStatus

    for allocation in _posted_prior_allocations([lot.purchase_line_id]):
        _validate_freight_source(allocation.cost_document)
        yield allocation.cost_document, partial(_post_adjustment, document=allocation.cost_document)
    loss = _loss_event_for_lot(lot)
    if loss and loss.valuation_status == TransitLossValuationStatus.POSTED:
        yield loss, partial(_post_loss_adjustment, loss_event=loss)


@transaction.atomic
def post_transit_sales_return_landed_cost_adjustments(*, lot, sales_return, user=None):
    """Restore the sold share of each already-posted freight or loss layer."""
    from goods_in_transit.models import GoodsInTransitLot
    from sales.models import SalesReturnStatus

    lot = GoodsInTransitLot.objects.select_for_update().get(pk=lot.pk)
    movement = sales_return.return_movement
    if movement is None:
        return []
    prior = sales_return.sale_line.sales_returns.filter(
        status=SalesReturnStatus.POSTED,
    ).exclude(pk=sales_return.pk)
    used = prior.aggregate(units=Sum("quantity"))["units"] or 0
    created = []
    for layer, post in _active_transit_layers(lot):
        sale_amount = _sale_layer_amount(layer, sales_return.sale_line_id)
        restored = _net_credit(_return_layers(layer, prior.values("return_movement_id")), COGS_ACCOUNT)
        pool = _CostShares(sale_amount, sales_return.sale_line.quantity, used=used, released=restored)
        amount = pool.take(sales_return.quantity)
        if amount:
            created.append(post(
                adjustment_type="SALES_RETURN",
                reference=movement.reference, movement=movement,
                debit_account=resolve_warehouse_account(sales_return.warehouse),
                credit_account=_account(COGS_ACCOUNT),
                amount=amount, posting_day=sales_return.return_date, actor=user,
            ))
    return created


def reverse_transit_return_layers(*, lot, sales_return, movement, user):
    """Mirror only the still-effective adjustments linked to this stock return.

    Caller holds the lot and product locks inside the return reversal.
    An account mapping may have changed since the original journal.
    """
    for layer, post in _active_transit_layers(lot):
        rows = _return_layers(layer, [sales_return.return_movement_id])
        amount = _net_credit(rows, COGS_ACCOUNT)
        if not amount:
            continue
        accounts = Account.objects.filter(
            pk__in=rows.values("journal_entry__lines__account_id")
        ).exclude(code=COGS_ACCOUNT)
        if accounts.count() != 1:
            raise LandedCostPostingError("Transit return has ambiguous inventory account evidence.")
        post(
            adjustment_type="SALES_RETURN_REVERSAL",
            reference=movement.reference, movement=movement,
            debit_account=_account(COGS_ACCOUNT), credit_account=accounts.get(),
            amount=amount, posting_day=movement.movement_date, actor=user,
        )


# ---------------------------------------------------------------------------
# Transit-loss purchase-wide valuation replay (Phase 11)
# ---------------------------------------------------------------------------

def _post_loss_adjustment(*, loss_event, adjustment_type, reference, movement,
                          debit_account, credit_account, amount, posting_day,
                          actor, party=None):
    """Post one compensating AFN journal anchored to a transit loss event."""
    signed = _q2(amount)
    if signed == 0:
        return None
    from goods_in_transit.models import TransitLossValuationAdjustment
    debit = debit_account if signed > 0 else credit_account
    credit = credit_account if signed > 0 else debit_account
    value = abs(signed)
    base = _base_currency()
    fingerprint_ref = str(reference)[:200]
    existing = TransitLossValuationAdjustment.objects.filter(
        loss_event=loss_event, source_reference=fingerprint_ref,
        adjustment_type=adjustment_type,
    ).first()
    if existing:
        if existing.amount_afn != value or existing.movement_id != getattr(movement, "pk", None):
            raise LandedCostPostingError(
                "Existing transit loss valuation adjustment does not match the planned adjustment."
            )
        return existing
    number = next_document_number("JE", _jalali_year(posting_day))
    entry = post_journal(
        number=number, posting_date=posting_day,
        description=f"Transit loss {adjustment_type.lower()} adjustment: lot {loss_event.lot_id}",
        lines=[
            {"account": debit, "debit": value, "reference": reference,
             "description": f"Transit loss valuation lot {loss_event.lot_id}"},
            {"account": credit, "credit": value, "reference": reference,
             "description": f"Transit loss valuation lot {loss_event.lot_id}"},
        ],
        source_type="TRANSIT_LOSS_VALUATION_ADJUSTMENT",
        source_id=f"TRANSIT-LOSS:{loss_event.pk}:{adjustment_type}:{getattr(movement, 'pk', reference)}",
        currency=base, rate=Decimal("1.0000"), rate_date=posting_day,
        created_by=actor,
        idempotency_key=f"transit-loss:{loss_event.pk}:adjustment:{adjustment_type}:{getattr(movement, 'pk', reference)}",
    )
    if party is not None:
        payable_line = (
            entry.lines.filter(account=debit).first() if debit == _account(PAYABLE_ACCOUNT)
            else entry.lines.filter(account=credit).first()
        )
        if payable_line is not None:
            attribute_journal_line(payable_line, party=party, user=actor)
    return TransitLossValuationAdjustment.objects.create(
        loss_event=loss_event, source_reference=fingerprint_ref,
        adjustment_type=adjustment_type, movement=movement,
        amount_afn=value, journal_entry=entry,
    )


def _loss_rounding_tolerance_afn(*, good_quantity, credit_terms):
    """Maximum legitimate |residual| for a transit-loss valuation, in AFN.

    Derivation from the project's own precision contract (no invented
    allowance):
    - ``delta_per_unit`` is a difference of two 4dp HALF_UP values
      (final unit and old unit), so its error is at most
      0.00005 + 0.00005 = 0.0001 AFN per good unit -> ``0.0001 * G``.
    - Each amount that was summed into the transit credit was rounded to
      the 2dp journal precision, error at most 0.005 each ->
      ``0.005 * credit_terms``.
    - The expected lost-unit value itself is one 2dp rounding -> ``0.005``.
    Anything larger cannot be rounding: it means a source allocation is
    missing, duplicated, or the replay maps disagree, and the posting
    must fail closed instead of hiding the gap in COGS.
    """
    return _q2(
        Decimal("0.0001") * Decimal(good_quantity)
        + Decimal("0.005") * Decimal(credit_terms)
        + Decimal("0.005")
    )


def _assert_loss_residual_within_tolerance(*, residual, tolerance_afn, lot_id):
    if abs(residual) > tolerance_afn:
        raise LandedCostPostingError(
            f"Transit loss valuation for lot {lot_id} leaves a discrepancy of "
            f"{residual} AFN against account 1430, exceeding the maximum "
            f"rounding tolerance of {tolerance_afn} AFN; a source allocation "
            "is missing, duplicated, or inconsistent. Rolling back."
        )


def _post_loss_purchase_return_adjustment(*, loss_event, reference, movement,
                                          warehouse, payable_party,
                                          inventory_delta, payable_delta,
                                          posting_day, actor):
    """Loss analogue of ``_post_purchase_return_adjustment`` (same split rule)."""
    inventory_delta = _q2(inventory_delta)
    payable_delta = _q2(payable_delta)
    if inventory_delta == 0 and payable_delta == 0:
        return None
    inventory_account = resolve_warehouse_account(warehouse)
    payable = _account(PAYABLE_ACCOUNT)
    cogs = _account(COGS_ACCOUNT)
    lines = []
    if payable_delta > 0:
        lines.append({"account": payable, "debit": payable_delta, "reference": reference,
                      "description": "Transit-loss adjustment to supplier return claim"})
    elif payable_delta < 0:
        lines.append({"account": payable, "credit": abs(payable_delta), "reference": reference,
                      "description": "Reverse transit-loss adjustment to supplier return claim"})
    if inventory_delta > 0:
        lines.append({"account": inventory_account, "credit": inventory_delta, "reference": reference,
                      "description": "Remove loss-adjusted AVCO from returned stock"})
    elif inventory_delta < 0:
        lines.append({"account": inventory_account, "debit": abs(inventory_delta), "reference": reference,
                      "description": "Reverse loss-adjusted AVCO removal"})
    debit_total = sum((line.get("debit", Decimal("0")) for line in lines), Decimal("0"))
    credit_total = sum((line.get("credit", Decimal("0")) for line in lines), Decimal("0"))
    if debit_total > credit_total:
        lines.append({"account": cogs, "credit": debit_total - credit_total,
                      "reference": reference, "description": "Purchase-return cost variance"})
    elif credit_total > debit_total:
        lines.append({"account": cogs, "debit": credit_total - debit_total,
                      "reference": reference, "description": "Purchase-return cost variance"})
    if sum((line.get("debit", Decimal("0")) for line in lines), Decimal("0")) != sum(
        (line.get("credit", Decimal("0")) for line in lines), Decimal("0")
    ):
        raise LandedCostPostingError("Transit loss purchase-return adjustment journal failed to balance.")
    base = _base_currency()
    digest = hashlib.sha256(str(movement.pk).encode()).hexdigest()[:20]
    entry = post_journal(
        number=next_document_number("JE", _jalali_year(posting_day)),
        posting_date=posting_day,
        description=f"Transit loss purchase-return adjustment: lot {loss_event.lot_id}",
        lines=lines, source_type="TRANSIT_LOSS_VALUATION_ADJUSTMENT",
        source_id=f"TRANSIT-LOSS:{loss_event.pk}:PURCHASE_RETURN:{digest}",
        currency=base, rate=Decimal("1.0000"), rate_date=posting_day,
        created_by=actor,
        idempotency_key=f"transit-loss:{loss_event.pk}:adjustment:PURCHASE_RETURN:{movement.pk}",
    )
    payable_line = entry.lines.filter(account=payable).first()
    if payable_line is not None and payable_party is not None:
        attribute_journal_line(payable_line, party=payable_party, user=actor)
    from goods_in_transit.models import TransitLossValuationAdjustment
    return TransitLossValuationAdjustment.objects.create(
        loss_event=loss_event, source_reference=reference[:200],
        adjustment_type="PURCHASE_RETURN", movement=movement,
        amount_afn=max(abs(inventory_delta), abs(payable_delta),
                       abs(inventory_delta - payable_delta)),
        journal_entry=entry,
    )


def _resolved_base_cost(link):
    """Trace the original temporary issue share and its signed receipt adjustment."""
    obligation = link.obligation
    origin = obligation.sale_allocation if obligation.sale_allocation_id else obligation.warehouse_check
    entry = origin.cogs_journal if origin else None
    if (not entry or entry.status != "POSTED" or entry.source_type != "SALES_COGS"
            or entry.afn_total != _q2(obligation.original_quantity * obligation.temporary_unit_cost_afn)):
        raise LandedCostPostingError("Missing temporary COGS journal for Transit loss.")
    previous = obligation.receipt_allocations.filter(pk__lt=link.pk).aggregate(qty=Sum("quantity"))["qty"] or 0
    pool = _CostShares(entry.afn_total, obligation.original_quantity)
    pool.take(previous)
    booked = pool.take(link.quantity)

    # The receipt resolves the temporary rate through a separate journal.
    # An exact match deliberately has no journal.
    difference = _q2(link.quantity * (
        link.receipt_movement.unit_cost_afn - obligation.temporary_unit_cost_afn
    ))
    rows = list(obligation.adjustments.filter(receipt_movement_id=link.receipt_movement_id)
                .select_related("journal_entry"))
    if not difference and not rows:
        return booked
    if (len(rows) != 1 or rows[0].quantity != link.quantity or rows[0].difference != difference
            or rows[0].journal_entry.status != "POSTED"
            or rows[0].journal_entry.source_type != "SALES_COGS_ADJUSTMENT"
            or rows[0].journal_entry.afn_total != abs(difference)):
        raise LandedCostPostingError("Inconsistent negative COGS adjustment for Transit loss.")
    return booked + difference


@transaction.atomic
def post_transit_loss_valuation(*, loss_event, user=None):
    """Post the purchase-wide valuation replay for a confirmed transit loss.

    Reuses the landed-cost AVCO replay: baseline values this lot's receipts
    at the old unit cost (invoice base + posted landed costs over N), the
    revised map values them at the final unit cost over good quantity G.
    Compensating journals move the lost units' AFN cost from 1430 to the
    surviving units' destinations. No posted journal/movement is rewritten.
    The caller owns the surrounding transaction (loss event + lot closure),
    so any failure here rolls the whole recording back.
    """
    from django.utils import timezone as _tz
    from goods_in_transit.models import (
        GoodsInTransitLot, TransitLossValuationStatus, TransitReceipt, TransitPurchaseCompletion,
    )
    from sales.models import NegativeCOGSReceiptAllocation, SalesReturn, TransitSaleAllocation
    from .models import PurchaseReturn

    event = type(loss_event).objects.select_for_update().get(pk=loss_event.pk)
    if event.valuation_status == TransitLossValuationStatus.POSTED:
        return event
    actor = user or event.created_by
    if actor is not None and not getattr(actor, "is_authenticated", False):
        raise LandedCostPostingError("Authenticated user required.")
    day = event.loss_date
    assert_posting_date_open(day)

    lot = GoodsInTransitLot.objects.select_for_update().select_related(
        "purchase", "purchase_line", "purchase_line__purchase",
        "purchase_line__product", "product", "currency",
    ).get(pk=event.lot_id)
    if not TransitPurchaseCompletion.objects.filter(purchase_id=lot.purchase_id).exists():
        raise LandedCostPostingError("Transit loss valuation is blocked until the whole purchase is marked complete.")
    line = lot.purchase_line
    if lot.original_quantity != line.quantity:
        raise LandedCostPostingError(
            f"Transit lot {lot.pk} original quantity does not match purchase line {line.pk}."
        )
    # Posted transit supplier returns have already reduced account 1430 and
    # supplier payable at the purchase-invoice unit price. They are excluded
    # from the remaining base-cost pool and from the good-quantity denominator;
    # direct costs already incurred remain capitalized and are spread over
    # the surviving good units.
    returned_quantity = sum(PurchaseReturn.objects.filter(
        transit_lot=lot, status="POSTED",
    ).values_list("quantity", flat=True))
    original_quantity = lot.original_quantity
    owned_quantity = original_quantity - returned_quantity
    good_quantity = owned_quantity - event.quantity
    if owned_quantity <= 0 or good_quantity <= 0:
        raise LandedCostPostingError("Transit returns and loss must leave a positive good quantity.")

    # Lock the product row to serialize against landed-cost posting (same
    # product-level discipline as post_landed_cost).
    product_model = type(line.product)
    list(product_model.objects.select_for_update().filter(
        pk=line.product_id
    ).order_by("pk").values_list("pk", flat=True))

    prior = list(LandedCostAllocation.objects.filter(
        purchase_line__product_id=line.product_id,
        cost_document__status=LandedCostStatus.POSTED,
        cost_document__reversal__isnull=True,
    ).select_related("purchase_line", "cost_document__journal_entry").order_by(
        "cost_document__cost_date", "id"
    ))
    valuation_line_ids = {row.purchase_line_id for row in prior} | {line.pk} | _posted_loss_line_ids([line.product_id])
    valuation_lines = list(PurchaseLine.objects.filter(
        pk__in=valuation_line_ids
    ).select_related(
        "purchase", "purchase__warehouse", "purchase__currency", "product"
    ).order_by("pk"))
    landed_pool_afn = sum(
        (row.afn_amount for row in prior if row.purchase_line_id == line.pk),
        Decimal("0.00"),
    )

    # The loss event has already closed the lot. Its quantity was the last
    # undisposed quantity immediately before closure.
    from goods_in_transit.valuation import transit_base_evidence
    try:
        evidence = transit_base_evidence(lot, remaining_quantity=event.quantity)
    except ValueError as exc:
        raise LandedCostPostingError(str(exc)) from exc
    freight_released = sum(
        (_TransitCostPool._prior_credits(row, lot) for row in prior if row.purchase_line_id == line.pk),
        Decimal("0.00"),
    )
    if freight_released > landed_pool_afn:
        raise LandedCostPostingError("Released freight exceeds the posted cost for this lot.")
    source_afn = evidence.source_afn
    pool_afn = source_afn - evidence.returned_afn + landed_pool_afn
    released_afn = evidence.posted_afn - evidence.returned_afn + freight_released
    expected_transit_credit = pool_afn - released_afn
    if expected_transit_credit < 0:
        raise LandedCostPostingError("Transit credits exceed the lot's AFN cost pool.")

    # Stock uses the provisional 4dp movement cost. The ledger holds the
    # actual rounded trip credits. Reconcile the two without rewriting either.
    old_base_afn = _q4(lot.unit_cost * lot.rate)
    final_unit_afn = _q4(pool_afn / Decimal(good_quantity))
    old_unit_afn = old_base_afn + (
        _q4(landed_pool_afn / Decimal(owned_quantity)) if landed_pool_afn else Decimal("0")
    )
    delta_per_unit = _q4(final_unit_afn - old_unit_afn)
    # Allocate the 4dp final basis cumulatively. Subtract each destination's
    # actual AFN postings, including freight corrections, rather than an
    # average of all trips which loses their individual FX and cent splits.
    targets = _CostShares(_q2(final_unit_afn * good_quantity), good_quantity)
    costs = [row.cost_document for row in prior if row.purchase_line_id == line.pk]
    for document in costs:
        _validate_freight_source(document)
    if any(document.cost_date > day for document in costs):
        raise LandedCostPostingError("Loss valuation cannot precede a posted direct cost.")

    denominator = {line.pk: owned_quantity}
    baseline_extra = _extra_cost_map(
        valuation_lines, prior, denominator_by_line_id=denominator,
    )
    revised_extra = _extra_cost_map(
        valuation_lines, prior, denominator_by_line_id=denominator,
        extra_delta_by_line_id={line.pk: delta_per_unit},
    )
    allowed_negative_issue_ids = set(
        NegativeCOGSReceiptAllocation.objects.filter(
            obligation__product_id=line.product_id,
            receipt_movement__product_id=line.product_id,
        ).values_list("obligation__movement_id", flat=True)
    )
    movements, baseline, revised, base_state, revised_state, in_for_out = _simulate_product(
        line.product_id, baseline_extra, revised_extra, lot.ownership_date,
        allowed_negative_issue_ids=allowed_negative_issue_ids,
    )

    transit_account = _account(TRANSIT_ACCOUNT)
    cogs_account = _account(COGS_ACCOUNT)
    distributed_dr = Decimal("0.00")   # total debited to surviving destinations
    transit_credit = Decimal("0.00")   # total credited out of 1430 directly
    transit_credit_terms = 0           # number of 2dp amounts summed above

    # Receipt quantities that settled a prior negative issue belong to COGS.
    # Track the amount still to explain after every regular receipt and sale.
    unapplied = released_afn
    receipts = TransitReceipt.objects.filter(
        lot=lot, stock_movement__isnull=False,
    ).select_related("stock_movement", "warehouse", "journal_entry").order_by("id")
    resolved = defaultdict(int)
    resolved_base = defaultdict(Decimal)
    links = {}
    for receipt in receipts:
        allocations = list(NegativeCOGSReceiptAllocation.objects.filter(
            receipt_movement=receipt.stock_movement
        ).select_related(
            "obligation__movement", "obligation__sale_allocation__cogs_journal",
            "obligation__warehouse_check__cogs_journal", "receipt_movement",
        ).order_by("id"))
        booked = receipt.journal_entry.afn_total
        for link in allocations:
            base = _resolved_base_cost(link)
            booked -= base
            resolved_base[link.obligation_id] += base
            resolved[link.obligation_id] += link.quantity
            links.setdefault(link.obligation_id, link)
        units = receipt.company_quantity or receipt.stock_movement.quantity
        held = units - sum(link.quantity for link in allocations)
        if held < 0:
            raise LandedCostPostingError("Transit receipt resolves more than its company quantity.")
        booked += sum(_receipt_layer_amount(cost, receipt.stock_movement) for cost in costs)
        unapplied -= booked
        value = targets.take(held) - booked
        row = _post_loss_adjustment(
            loss_event=event, adjustment_type="TRANSIT_RECEIPT",
            reference=receipt.stock_movement.reference,
            movement=receipt.stock_movement,
            debit_account=resolve_warehouse_account(receipt.warehouse),
            credit_account=transit_account, amount=value,
            posting_day=day, actor=actor,
        )
        if row is not None:
            transit_credit += value
            transit_credit_terms += 1

    # A corrected freight layer may span several negative issues. Their
    # combined prior credit is known after removing every sale and receipt.
    sales = list(TransitSaleAllocation.objects.filter(
        transit_lot=lot
    ).select_related("sale_line", "cogs_journal").order_by("pk"))
    sale_costs = {}
    for sale in sales:
        booked = sale.cogs_journal.afn_total + sum(
            _sale_layer_amount(cost, sale.sale_line_id) for cost in costs
        )
        sale_costs[sale.pk] = booked
        unapplied -= booked
    unapplied -= sum(resolved_base.values())
    if unapplied < 0 or (unapplied and not resolved):
        raise LandedCostPostingError("Transit loss has unexplained prior AFN credits.")
    if resolved:
        settled = _CostShares(unapplied, sum(resolved.values()))
        for obligation_id, quantity in sorted(resolved.items()):
            link = links[obligation_id]
            amount = targets.take(quantity) - resolved_base[obligation_id] - settled.take(quantity)
            reference = f"{link.obligation.movement.reference}:NEGATIVE-RECEIPT:{link.receipt_movement_id}"
            row = _post_loss_adjustment(
                loss_event=event, adjustment_type="NEGATIVE_COGS_OBLIGATION",
                reference=reference, movement=link.obligation.movement,
                debit_account=cogs_account, credit_account=transit_account,
                amount=amount, posting_day=day, actor=actor,
            )
            if row is not None:
                transit_credit += amount
                transit_credit_terms += 1
                distributed_dr += amount

    return_shares = {}
    for sale in sales:
        value = targets.take(sale.quantity) - sale_costs[sale.pk]
        if value < 0:
            raise LandedCostPostingError("Transit sale credits exceed the final cost of its units.")
        return_shares.update(_returned_shares(sale, value))
        row = _post_loss_adjustment(
            loss_event=event, adjustment_type="TRANSIT_SALE",
            reference=f"TRANSIT-SALE:{sale.sale_line_id}",
            movement=None, debit_account=cogs_account,
            credit_account=transit_account, amount=value,
            posting_day=day, actor=actor,
        )
        if row is not None:
            transit_credit += value
            transit_credit_terms += 1
            distributed_dr += value
    if targets.used != good_quantity:
        raise LandedCostPostingError("Transit loss destinations do not account for all surviving units.")

    # --- Warehouse Kardex replay deltas (sales, transfers, returns) ---
    inventory_delta = Decimal("0.00")
    for movement in movements:
        if movement.movement_date < lot.ownership_date:
            continue
        delta = Decimal("0.00")
        if movement.movement_type in (
            MovementType.SALES_ISSUE, MovementType.TRANSFER_OUT,
            MovementType.PURCHASE_RETURN,
        ):
            delta = _q2(revised[movement.pk]["relief"] - baseline[movement.pk]["relief"])
        elif movement.movement_type == MovementType.SALES_RETURN:
            delta = return_shares.get(
                movement.pk, _q2(revised[movement.pk]["inbound"] - baseline[movement.pk]["inbound"])
            )
        if delta == 0:
            continue
        if movement.movement_type == MovementType.SALES_ISSUE:
            _post_loss_adjustment(
                loss_event=event, adjustment_type=_issue_adjustment_type(movement),
                reference=movement.reference, movement=movement,
                debit_account=cogs_account,
                credit_account=resolve_warehouse_account(movement.warehouse),
                amount=delta, posting_day=day, actor=actor,
            )
            distributed_dr += delta
        elif movement.movement_type == MovementType.TRANSFER_OUT:
            transfer_in = in_for_out.get(movement.pk)
            if transfer_in is None:
                raise LandedCostPostingError("Transfer-out has no paired transfer-in.")
            _post_loss_adjustment(
                loss_event=event, adjustment_type="WAREHOUSE_TRANSFER",
                reference=movement.reference, movement=movement,
                debit_account=resolve_warehouse_account(transfer_in.warehouse),
                credit_account=resolve_warehouse_account(movement.warehouse),
                amount=delta, posting_day=day, actor=actor,
            )
        elif movement.movement_type == MovementType.PURCHASE_RETURN:
            inventory_return, _sales_return, purchase_return = _movement_return_context(movement)
            if inventory_return is None or purchase_return is None:
                raise LandedCostPostingError(
                    f"Purchase return {movement.reference} has no posted supplier-claim document."
                )
            source_before = baseline.get(inventory_return.source_movement_id)
            source_after = revised.get(inventory_return.source_movement_id)
            if source_before is None or source_after is None:
                raise LandedCostPostingError(
                    "Purchase-return source receipt is missing from valuation replay."
                )
            source_unit_delta = source_after["unit"] - source_before["unit"]
            payable_delta = _q2(source_unit_delta * Decimal(abs(movement.quantity)))
            _post_loss_purchase_return_adjustment(
                loss_event=event, reference=movement.reference,
                movement=movement, warehouse=movement.warehouse,
                payable_party=purchase_return.supplier,
                inventory_delta=delta, payable_delta=payable_delta,
                posting_day=day, actor=actor,
            )
            distributed_dr += payable_delta + (delta - payable_delta)
        elif movement.movement_type == MovementType.SALES_RETURN:
            _inventory_return, sales_return, _purchase_return = _movement_return_context(movement)
            if sales_return is None:
                raise LandedCostPostingError(
                    f"Sales return {movement.reference} has no posted commercial return."
                )
            _post_loss_adjustment(
                loss_event=event, adjustment_type="SALES_RETURN",
                reference=movement.reference, movement=movement,
                debit_account=resolve_warehouse_account(movement.warehouse),
                credit_account=cogs_account, amount=delta,
                posting_day=day, actor=actor,
            )
            distributed_dr -= delta
    for warehouse_id, pair in revised_state.items():
        before = base_state.get(warehouse_id, [0, Decimal("0")])
        inventory_delta += _q2(pair[1] - before[1])
    # The receipt reclass above debits warehouses for the full received
    # share; Kardex issue/return deltas then move the sold/returned share
    # out, leaving exactly the ending-inventory uplift in warehouse accounts.
    distributed_dr += inventory_delta

    # --- Reconcile against the lost units' value still sitting in 1430 ---
    residual = _q2(expected_transit_credit - transit_credit)
    # A residual is legitimate ONLY as accumulated precision rounding.
    # Beyond the derived tolerance it proves a missing/duplicated source
    # allocation or a replay inconsistency: fail closed, roll back, and
    # never hide the difference in COGS as a fake "rounding" amount.
    _assert_loss_residual_within_tolerance(
        residual=residual,
        tolerance_afn=_loss_rounding_tolerance_afn(
            good_quantity=good_quantity, credit_terms=transit_credit_terms,
        ),
        lot_id=lot.pk,
    )
    if residual:
        # Receipt reclass + transit-sale credits should already equal the
        # lost value; a cent-level remainder is posted visibly, never hidden.
        # Positive residual: more credit must leave 1430 (Dr COGS / Cr 1430).
        # Negative residual: too much left 1430 (Dr 1430 / Cr COGS).
        row = _post_loss_adjustment(
            loss_event=event, adjustment_type="ROUNDING_RESIDUAL",
            reference=f"TRANSIT-LOSS:{event.pk}:ROUNDING",
            movement=None,
            debit_account=cogs_account if residual > 0 else transit_account,
            credit_account=transit_account if residual > 0 else cogs_account,
            amount=abs(residual), posting_day=day, actor=actor,
        )
        if row is not None:
            transit_credit += residual
            distributed_dr += residual
    if _q2(transit_credit) != expected_transit_credit:
        raise LandedCostPostingError(
            "Transit loss valuation does not reconcile to the lost units' "
            "value in account 1430; rolling back."
        )

    # Destination-side reconciliation, verified from the actual posted
    # journal lines (not just the in-memory plan): every adjustment must
    # carry its journal, every journal must balance, and the net credit
    # leaving 1430 must equal the net debit absorbed by the destination
    # accounts (warehouse inventory, COGS, payable, ...).
    from accounting.models import JournalLine
    adjustment_rows = list(event.valuation_adjustments.select_related("journal_entry"))
    journal_ids = [row.journal_entry_id for row in adjustment_rows]
    if len(journal_ids) != len(set(journal_ids)):
        raise LandedCostPostingError(
            "Transit loss valuation adjustments share a journal entry; rolling back."
        )
    lines = JournalLine.objects.filter(entry_id__in=journal_ids)
    net_transit_credit = sum(
        (row.credit - row.debit for row in lines if row.account_id == transit_account.pk),
        Decimal("0.00"),
    )
    net_destination_debit = sum(
        (row.debit - row.credit for row in lines if row.account_id != transit_account.pk),
        Decimal("0.00"),
    )
    total_debit = sum((row.debit for row in lines), Decimal("0.00"))
    total_credit = sum((row.credit for row in lines), Decimal("0.00"))
    if total_debit != total_credit or total_debit <= 0 and expected_transit_credit > 0:
        raise LandedCostPostingError(
            "Transit loss valuation journals do not balance; rolling back."
        )
    if _q2(net_transit_credit) != expected_transit_credit or _q2(net_destination_debit) != expected_transit_credit:
        raise LandedCostPostingError(
            "Transit loss destination accounts do not reconcile to the "
            "amount leaving account 1430; rolling back."
        )

    event.good_quantity = good_quantity
    event.final_unit_cost_afn = final_unit_afn
    event.landed_pool_afn_at_valuation = landed_pool_afn
    event.valuation_status = TransitLossValuationStatus.POSTED
    event.valuation_posted_at = _tz.now()
    # Private, per-instance authorization for the single legal
    # PENDING -> POSTED transition (enforced in TransitLossEvent.save).
    # It is never persisted and no public helper sets it.
    event._valuation_posting_authorized = True
    event.save(update_fields=[
        "valuation_status", "good_quantity", "final_unit_cost_afn",
        "landed_pool_afn_at_valuation", "valuation_posted_at",
    ])
    record_audit_event(
        user=actor, action=AuditAction.POST, entity="TransitLossEvent",
        entity_id=event.pk, reference=lot.purchase.document_number,
        previous_state={"valuation_status": TransitLossValuationStatus.PENDING},
        new_state={
            "valuation_status": TransitLossValuationStatus.POSTED,
            "good_quantity": good_quantity,
            "final_unit_cost_afn": str(final_unit_afn),
            "adjustment_ids": list(
                event.valuation_adjustments.order_by("id").values_list("pk", flat=True)
            ),
        },
        reason=event.reason,
    )
    return event


@transaction.atomic
def reverse_transit_loss_valuation(*, loss_event, reversal_date, reason,
                                   user=None, idempotency_key=None):
    """Governed correction of a posted transit-loss valuation (Phase 11 A.4).

    Mirrors the approved landed-cost reversal pattern: original event,
    snapshot and adjustment journals stay immutable; compensating mirror
    journals are posted on the reversal date, the lot's pre-loss transit
    quantity/status is restored, and the event becomes REVERSED so a
    corrected loss can be recorded under the same completion evidence.

    Fail-closed: any later stock movement or landed-cost posting that
    may have consumed the loss layer blocks the correction, because
    revaluing those later events needs a separate chronology replay.
    """
    from datetime import date as _date

    from django.utils import timezone as _tz

    from goods_in_transit.models import (
        GoodsInTransitLot, TransitLossEvent, TransitLossValuationReversal,
        TransitLossValuationReversalAdjustment, TransitLotStatus,
        TransitLossValuationStatus, TransitReceipt,
    )
    from sales.models import TransitSaleAllocation

    event_id = getattr(loss_event, "pk", loss_event)
    if user is not None and not getattr(user, "is_authenticated", False):
        raise LandedCostPostingError("Authenticated user required.")
    if not isinstance(reversal_date, _date):
        raise LandedCostPostingError("A valid reversal date is required.")
    if not isinstance(reason, str) or not reason.strip():
        raise LandedCostPostingError("A reversal reason is required.")
    reason = reason.strip()
    if len(reason) > 500:
        raise LandedCostPostingError("Reversal reason must be at most 500 characters.")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise LandedCostPostingError("A valid idempotency key is required.")
    idempotency_key = idempotency_key.strip()
    if len(idempotency_key) > 128:
        raise LandedCostPostingError("Idempotency key must be at most 128 characters.")

    event = TransitLossEvent.objects.select_for_update().get(pk=event_id)
    actor = user or event.created_by
    # Check under the event lock so a waiting duplicate sees the committed reversal.
    existing_key = TransitLossValuationReversal.objects.filter(
        idempotency_key=idempotency_key
    ).first()
    if existing_key is not None:
        if (
            existing_key.loss_event_id == event.pk
            and existing_key.created_by_id == getattr(actor, "pk", None)
            and existing_key.reversal_date == reversal_date
            and existing_key.reason == reason
        ):
            return existing_key
        raise LandedCostPostingError(
            "Idempotency key was already used for a different reversal."
        )
    if TransitLossValuationReversal.objects.filter(loss_event=event).exists():
        raise LandedCostPostingError(
            "This transit loss valuation has already been reversed."
        )
    if event.valuation_status == TransitLossValuationStatus.REVERSED:
        raise LandedCostPostingError(
            "This transit loss valuation has already been reversed."
        )
    if event.valuation_status != TransitLossValuationStatus.POSTED:
        raise LandedCostPostingError(
            "Only a posted transit loss valuation can be reversed."
        )
    if reversal_date < event.loss_date:
        raise LandedCostPostingError(
            "Reversal date cannot precede the transit loss date."
        )
    assert_posting_date_open(reversal_date)

    lot = GoodsInTransitLot.objects.select_for_update().get(pk=event.lot_id)
    line = lot.purchase_line
    # Serialize against landed-cost posting / AVCO consumers of this layer.
    product_model = type(line.product)
    list(product_model.objects.select_for_update().filter(
        pk=line.product_id
    ).order_by("pk").values_list("pk", flat=True))

    if event.valuation_posted_at is None:
        raise LandedCostPostingError(
            "Posted transit loss valuation has no posting timestamp."
        )
    if StockMovement.objects.filter(
        product_id=line.product_id, created_at__gt=event.valuation_posted_at,
    ).exists():
        raise LandedCostPostingError(
            "Cannot reverse this transit loss valuation after a later stock "
            "movement; that movement may have consumed its AVCO layer."
        )
    if TransitReceipt.objects.filter(
        lot=lot, created_at__gt=event.valuation_posted_at,
    ).exists():
        raise LandedCostPostingError(
            "Cannot reverse this transit loss valuation after a later Transit receipt."
        )
    if TransitSaleAllocation.objects.filter(
        transit_lot=lot, created_at__gt=event.valuation_posted_at,
    ).exists():
        raise LandedCostPostingError(
            "Cannot reverse this transit loss valuation after a later Transit sale."
        )
    if LandedCostDocument.objects.filter(
        status=LandedCostStatus.POSTED,
        posted_at__gt=event.valuation_posted_at,
        allocations__purchase_line_id=line.pk,
        reversal__isnull=True,
    ).exists():
        raise LandedCostPostingError(
            "Cannot reverse this transit loss valuation after a later "
            "landed-cost posting used its good-quantity denominator."
        )

    adjustments = list(
        event.valuation_adjustments.select_related("journal_entry").select_for_update(
            of=("journal_entry",)
        ).order_by("journal_entry_id")
    )
    for adjustment in adjustments:
        source = adjustment.journal_entry
        if (source.status != "POSTED" or source.reverses_id
                or source.source_type != "TRANSIT_LOSS_VALUATION_ADJUSTMENT"
                or not source.source_id.startswith(f"TRANSIT-LOSS:{event.pk}:")
                or source.posting_date > reversal_date or source.afn_total != adjustment.amount_afn):
            raise LandedCostPostingError("Cannot reverse an inconsistent Transit loss adjustment.")
    reversal = TransitLossValuationReversal.objects.create(
        loss_event=event, reversal_date=reversal_date, reason=reason,
        idempotency_key=idempotency_key, created_by=actor,
    )
    base = _base_currency()
    for adjustment in adjustments:
        original = adjustment.journal_entry
        mirror_lines = []
        for original_line in original.lines.all().order_by("id"):
            swapped = {
                "account": original_line.account,
                "reference": original_line.reference,
                "description": f"Reversal of transit loss valuation: {reason}",
            }
            if original_line.debit:
                swapped["credit"] = original_line.debit
            else:
                swapped["debit"] = original_line.credit
            mirror_lines.append(swapped)
        entry = post_journal(
            number=next_document_number("JE", _jalali_year(reversal_date)),
            posting_date=reversal_date,
            description=(
                f"Reversal of transit loss valuation lot {lot.pk}: {reason}"
            ),
            lines=mirror_lines,
            source_type="TRANSIT_LOSS_VALUATION_REVERSAL",
            source_id=f"TRANSIT-LOSS:{event.pk}:REVERSAL:{adjustment.pk}",
            currency=base, rate=Decimal("1.0000"), rate_date=reversal_date,
            created_by=actor,
            idempotency_key=(
                f"transit-loss-reversal:{reversal.pk}:adjustment:{adjustment.pk}"
            ),
        )
        TransitLossValuationReversalAdjustment.objects.create(
            reversal=reversal, original_adjustment=adjustment,
            journal_entry=entry,
        )

    # Restore the pre-loss transit state: the loss had consumed exactly
    # the lot's remaining quantity and closed it.
    lot.remaining_quantity = lot.remaining_quantity + event.quantity
    lot.status = TransitLotStatus.OPEN
    lot.save(
        allow_state_transition=True,
        update_fields={"remaining_quantity", "status"},
    )

    event.valuation_status = TransitLossValuationStatus.REVERSED
    event.valuation_reversed_at = _tz.now()
    event._valuation_reversal_authorized = True
    event.save(update_fields=["valuation_status", "valuation_reversed_at"])

    record_audit_event(
        user=actor, action=AuditAction.REVERSE, entity="TransitLossEvent",
        entity_id=event.pk, reference=lot.purchase.document_number,
        previous_state={"valuation_status": TransitLossValuationStatus.POSTED},
        new_state={
            "valuation_status": TransitLossValuationStatus.REVERSED,
            "reversal_id": reversal.pk,
            "reversal_date": reversal_date.isoformat(),
            "restored_remaining_quantity": lot.remaining_quantity,
        },
        reason=reason,
    )
    return reversal
