"""Allocate the invoice-backed Transit base value without rounding each trip.

This is the source-currency allocation boundary (Phase 0 §3.12). The
4dp provisional unit-cost snapshot remains unchanged; late landed costs and
loss adjustments remain separate canonical valuation layers. Callers hold
the existing lot row lock throughout calculation and posting.
"""
from dataclasses import dataclass
from decimal import Decimal

from core.money import quantize_half_up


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
    posted: Decimal
    posted_afn: Decimal
    returned_afn: Decimal


def transit_base_evidence(lot, *, remaining_quantity):
    """Read the immutable source and credits before a disposition or loss."""
    from purchases.models import PurchaseReturnStatus
    from accounting.models import JournalStatus

    line = lot.purchase_line
    if line.quantity != lot.original_quantity or line.purchase_id != lot.purchase_id:
        raise ValueError("Transit lot does not match its invoice source line.")
    source = line.net_total + line.freight_allocated
    consumed = 0
    posted = Decimal("0.00")
    journal_ids = set()
    posted_afn = Decimal("0.00")
    returned_afn = Decimal("0.00")

    def include(units, journal):
        nonlocal consumed, posted, posted_afn
        if (units <= 0 or journal is None or journal.pk in journal_ids
                or journal.currency_id != lot.currency_id
                or journal.rate != lot.rate or journal.afn_total is None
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
            if receipt.company_quantity or receipt.journal_entry_id:
                raise ValueError("Transit receipt has inconsistent ownership evidence.")
            continue
        units = receipt.company_quantity or receipt.stock_movement.quantity
        if units != receipt.stock_movement.quantity:
            raise ValueError("Transit receipt quantity disagrees with stock movement.")
        include(units, receipt.journal_entry)
    for sale in lot.sale_allocations.select_related("cogs_journal"):
        include(sale.quantity, sale.cogs_journal)
    for returned in lot.purchase_returns.filter(status=PurchaseReturnStatus.POSTED).select_related("journal_entry"):
        include(returned.quantity, returned.journal_entry)
        returned_afn += returned.journal_entry.afn_total
    if consumed != lot.original_quantity - remaining_quantity:
        raise ValueError("Transit owned quantity does not reconcile to posted base dispositions.")
    if posted > source:
        raise ValueError("Transit credits exceed the source invoice line.")
    return TransitBaseEvidence(source, posted, posted_afn, returned_afn)


def allocate_transit_base_value(lot, quantity):
    """Use exact invoice line and immutable base journal credits, never global GL balance."""
    evidence = transit_base_evidence(lot, remaining_quantity=lot.remaining_quantity)
    return cumulative_base_amount(
        source=evidence.source, original_quantity=lot.original_quantity,
        remaining_quantity=lot.remaining_quantity, quantity=quantity,
        already_allocated=evidence.posted,
    )
