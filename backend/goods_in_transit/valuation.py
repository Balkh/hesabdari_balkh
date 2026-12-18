"""Allocate the invoice-backed Transit base value without rounding each trip.

This is the source-currency allocation boundary (Phase 0 §3.12). The
4dp provisional unit-cost snapshot remains unchanged; late landed costs and
loss adjustments remain separate canonical valuation layers. Callers hold
the existing lot row lock throughout calculation and posting.
"""
from dataclasses import dataclass
from decimal import Decimal

from core.money import fx_equivalent, quantize_half_up


def cumulative_base_amount(*, source, original_quantity, remaining_quantity,
                           quantity, already_allocated):
    """New allocation = rounded cumulative entitlement minus posted allocations."""
    if not 0 < quantity <= remaining_quantity <= original_quantity:
        raise ValueError("Invalid Transit allocation quantity.")
    if source < 0 or already_allocated < 0 or already_allocated > source:
        raise ValueError("Transit source value or posted allocation is inconsistent.")
    consumed_after = original_quantity - remaining_quantity + quantity
    target = quantize_half_up(source * Decimal(consumed_after) / Decimal(original_quantity), 2)
    if consumed_after < original_quantity and target == source:
        raise ValueError("Combine Transit units to leave a positive value for the remaining quantity.")
    amount = target - already_allocated
    if amount <= 0:
        # Preserve the positive-journal invariant. Do not fabricate a penny or
        # silently write off an existing discrepancy on a historical lot.
        raise ValueError("Transit allocation is not positive; reconcile source history before posting.")
    return amount


@dataclass(frozen=True)
class TransitBaseEvidence:
    source: Decimal
    source_afn: Decimal
    posted: Decimal
    posted_afn: Decimal
    returned_afn: Decimal


def invoice_line_value(lot):
    """Validate the purchase once per operation and allocate its posted AFN in line order."""
    from accounting.models import JournalEntry, JournalStatus

    line = lot.purchase_line
    purchase = lot.purchase
    if (purchase.status != "POSTED" or purchase.delivery_mode != "IN_TRANSIT"
            or purchase.supplier_id != lot.supplier_id or purchase.purchase_date != lot.ownership_date
            or purchase.currency_id != lot.currency_id or purchase.exchange_rate != lot.rate
            or purchase.rate_date != lot.rate_date or line.quantity != lot.original_quantity
            or line.purchase_id != purchase.pk or line.product_id != lot.product_id):
        raise ValueError("Transit lot does not match its invoice source line.")
    # Read the current status even if the caller cached the purchase journal.
    journal = JournalEntry.objects.select_for_update(no_key=True).get(pk=lot.journal_entry_id)
    if (journal.status != JournalStatus.POSTED or journal.reverses_id
            or journal.source_type != "PURCHASE" or journal.source_id != purchase.document_number
            or journal.posting_date != lot.ownership_date or journal.currency_id != lot.currency_id
            or journal.rate != lot.rate or journal.rate_date != lot.rate_date
            or journal.total_debit != purchase.total or journal.total_credit != purchase.total
            or journal.afn_total != fx_equivalent(purchase.total, lot.rate)
            or not journal.lines.filter(account__code="1430", debit=purchase.total).exists()
            or not journal.lines.filter(account__code="2110", credit=purchase.total).exists()):
        raise ValueError("Transit purchase has inconsistent source journal evidence.")

    # The invoice is converted only once. Cumulative FX differences keep
    # every cent on its invoice regardless of which lot closes first.
    cumulative = Decimal("0.00")
    share = None
    for pk, net, freight in purchase.lines.order_by("pk").values_list("pk", "net_total", "freight_allocated"):
        amount = net + freight
        if pk == line.pk:
            share = fx_equivalent(cumulative + amount, lot.rate) - fx_equivalent(cumulative, lot.rate)
        cumulative += amount
    if cumulative != purchase.total or share is None:
        raise ValueError("Transit invoice line amounts do not match the source journal.")
    return line.net_total + line.freight_allocated, share


def _legacy_custody_split(receipt):
    """Prove the historical mixed receipt from its original custody rows."""
    if (not receipt.customer_custody_quantity
            or receipt.quantity != receipt.company_quantity + receipt.customer_custody_quantity):
        return False
    total = 0
    for row in receipt.customer_custody_rows.select_related("sale_line__sale", "sale_line__transit_allocation"):
        allocation = getattr(row.sale_line, "transit_allocation", None)
        if (allocation is None or allocation.transit_lot_id != receipt.lot_id
                or row.sale_line.transit_lot_id != receipt.lot_id or row.quantity > allocation.quantity
                or row.customer_id != row.sale_line.sale.customer_id
                or row.warehouse_id != receipt.warehouse_id or row.receipt_date != receipt.receipt_date):
            return False
        total += row.quantity
    return total == receipt.customer_custody_quantity


def validate_custody_arrival(lot):
    """Check ownership without assigning a value to a customer-only arrival."""
    if lot.remaining_quantity:
        raise ValueError("Company-owned units must be accounted for first.")
    _reconcile_transit(lot, remaining_quantity=0, custody_only=True)


def transit_base_evidence(lot, *, remaining_quantity):
    """Financial callers always require a movement and journal for every company receipt."""
    return _reconcile_transit(lot, remaining_quantity=remaining_quantity, custody_only=False)


def _reconcile_transit(lot, *, remaining_quantity, custody_only):
    from purchases.models import PurchaseReturnStatus
    from accounting.models import JournalStatus

    source, source_afn = invoice_line_value(lot)
    consumed = 0
    posted = Decimal("0.00")
    journal_ids = set()
    posted_afn = Decimal("0.00")
    returned_afn = Decimal("0.00")

    def include(units, journal, kind, day):
        nonlocal consumed, posted, posted_afn
        if (units <= 0 or journal is None or journal.pk in journal_ids
                or journal.currency_id != lot.currency_id
                or journal.rate != lot.rate or journal.rate_date != lot.rate_date
                or journal.source_type != kind or journal.posting_date != day or journal.reverses_id
                or journal.total_credit != journal.total_debit or journal.afn_total is None
                or journal.status != JournalStatus.POSTED):
            raise ValueError("Transit disposition has inconsistent base journal evidence.")
        transit_lines = list(journal.lines.filter(account__code="1430"))
        if len(transit_lines) != 1 or transit_lines[0].debit != 0 or transit_lines[0].credit <= 0:
            raise ValueError("Transit disposition has no unambiguous base credit.")
        if (transit_lines[0].credit != journal.total_credit
                or journal.afn_total != quantize_half_up(journal.total_credit * lot.rate, 2)):
            raise ValueError("Transit credit does not match its posted currency snapshot.")
        journal_ids.add(journal.pk)
        posted_afn += journal.afn_total
        consumed += units
        posted += transit_lines[0].credit

    for receipt in lot.receipts.select_related("journal_entry", "stock_movement"):
        # Old receipt rows predate the explicit company/custody split.
        if receipt.stock_movement_id is None:
            if receipt.journal_entry_id:
                raise ValueError("Transit receipt has inconsistent ownership evidence.")
            if receipt.company_quantity:
                # Legacy mixed receipts can prove physical quantities without
                # financial links. Never infer a credit or create stock here.
                if not custody_only or not _legacy_custody_split(receipt):
                    raise ValueError("Transit receipt has inconsistent ownership evidence.")
                consumed += receipt.company_quantity
            continue
        units = receipt.company_quantity or receipt.stock_movement.quantity
        if (units != receipt.stock_movement.quantity
                or receipt.stock_movement.product_id != lot.product_id
                or receipt.stock_movement.warehouse_id != receipt.warehouse_id
                or receipt.quantity != units + receipt.customer_custody_quantity):
            raise ValueError("Transit receipt quantity disagrees with stock movement.")
        include(units, receipt.journal_entry, "GOODS_IN_TRANSIT_RECEIPT", receipt.receipt_date)
    for sale in lot.sale_allocations.select_related("cogs_journal", "sale_line__sale"):
        include(sale.quantity, sale.cogs_journal, "SALES_COGS_TRANSIT", sale.sale_line.sale.sale_date)
    for returned in lot.purchase_returns.filter(status=PurchaseReturnStatus.POSTED).select_related("journal_entry"):
        include(returned.quantity, returned.journal_entry, "PURCHASE_RETURN", returned.return_date)
        if returned.journal_entry.total_credit != returned.amount:
            raise ValueError("Transit supplier claim does not match its journal.")
        returned_afn += returned.journal_entry.afn_total
    if consumed != lot.original_quantity - remaining_quantity:
        raise ValueError("Transit owned quantity does not reconcile to posted base dispositions.")
    if posted > source:
        raise ValueError("Transit credits exceed the source invoice line.")
    if custody_only:
        return None
    return TransitBaseEvidence(source, source_afn, posted, posted_afn, returned_afn)


def allocate_transit_base_value(lot, quantity):
    """Use exact invoice line and immutable base journal credits, never global GL balance."""
    evidence = transit_base_evidence(lot, remaining_quantity=lot.remaining_quantity)
    return cumulative_base_amount(
        source=evidence.source, original_quantity=lot.original_quantity,
        remaining_quantity=lot.remaining_quantity, quantity=quantity,
        already_allocated=evidence.posted,
    )


def transit_return_cost_afn(allocation, quantity):
    """Restore only the booked AFN share of this sale, under the sale-line lock.

    The provisional 4dp stock snapshot may differ from the invoice cents
    actually assigned to this sale. Freight and loss are separate journals.
    """
    from accounting.models import JournalStatus
    from sales.models import SalesReturnStatus

    source = allocation.cogs_journal
    line = allocation.sale_line
    lot = allocation.transit_lot
    if (line.quantity != allocation.quantity or line.transit_lot_id != lot.pk
            or source.status != JournalStatus.POSTED or source.reverses_id
            or source.source_type != "SALES_COGS_TRANSIT"
            or source.source_id != f"{line.sale.document_number}:LINE:{line.pk}"
            or source.currency_id != lot.currency_id or source.rate != lot.rate
            or source.afn_total != quantize_half_up(source.total_debit * lot.rate, 2)
            or source.total_credit != source.total_debit
            or not source.lines.filter(account__code="5100", debit=source.total_debit).exists()
            or not source.lines.filter(account__code="1430", credit=source.total_credit).exists()):
        raise ValueError("Transit sale has inconsistent posted COGS evidence.")

    used = 0
    restored = Decimal("0.00")
    prior = line.sales_returns.filter(status=SalesReturnStatus.POSTED).select_related(
        "cogs_journal", "cogs_journal__currency"
    ).select_for_update(of=("cogs_journal",))
    for returned in prior:
        entry = returned.cogs_journal
        if (not returned.return_movement_id or entry.status != JournalStatus.POSTED
                or entry.reverses_id or entry.source_type != "SALES_RETURN_COGS"
                or entry.source_id != returned.document_number
                or not entry.currency_id or not entry.currency.is_base
                or entry.afn_total != entry.total_credit):
            raise ValueError("Transit return has inconsistent posted COGS evidence.")
        used += returned.quantity
        restored += entry.total_credit
    return cumulative_base_amount(
        source=source.afn_total, original_quantity=allocation.quantity,
        remaining_quantity=allocation.quantity - used, quantity=quantity,
        already_allocated=restored,
    )
