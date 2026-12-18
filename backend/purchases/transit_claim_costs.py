"""Reallocate incurred direct costs when a Transit supplier claim changes good units.

The supplier journal covers invoice value only. Each live cost document owns
its compensating entries, so a subsequent cost reversal mirrors them too.
The purchase, lot and product are locked through the entire claim transaction.
"""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Sum

from inventory.models import MovementType
from inventory.services import resolve_warehouse_account
from sales.models import NegativeCOGSReceiptAllocation

from . import landed_cost_posting as costs
from .models import LandedCostAllocation, LandedCostStatus, PurchaseLine, PurchaseReturnStatus


def _reprice_dispositions(lot, allocation, units, post):
    """Recompute each destination from the allocation, less its signed postings."""
    document = allocation.cost_document
    pool = costs._CostShares(allocation.afn_amount, units)
    transit = costs._account(costs.TRANSIT_ACCOUNT)
    cogs = costs._account(costs.COGS_ACCOUNT)
    receipts = list(lot.receipts.filter(stock_movement__isnull=False).select_related(
        "stock_movement", "warehouse"
    ).order_by("pk"))
    negative = dict(NegativeCOGSReceiptAllocation.objects.filter(
        receipt_movement_id__in=[r.stock_movement_id for r in receipts],
    ).values("receipt_movement_id").annotate(units=Sum("quantity")).values_list(
        "receipt_movement_id", "units"
    ))
    prior_negative = costs._TransitCostPool._prior_credits(allocation, lot)
    returned_shares = {}
    receipt_changes = {}
    # A late invoice replays receipts, resolved shortages, then sales. Later
    # trips and sales consume the same pool in posting order.
    events = []
    cutoff = document.journal_entry_id
    for receipt in receipts:
        movement = receipt.stock_movement
        used = negative.get(movement.pk, 0)
        if (not receipt.journal_entry_id or receipt.company_quantity != movement.quantity
                or movement.warehouse_id != receipt.warehouse_id or movement.product_id != lot.product_id
                or used > receipt.company_quantity):
            raise costs.LandedCostPostingError("Inconsistent Transit receipt ownership evidence.")
        order = 0 if receipt.journal_entry_id < cutoff else receipt.journal_entry_id
        events.append((order, 0, receipt.pk, receipt, receipt.company_quantity - used))
        if used:
            events.append((order, 1, receipt.pk, receipt, used))
    for sale in lot.sale_allocations.select_related("sale_line", "cogs_journal"):
        order = 0 if sale.cogs_journal_id < cutoff else sale.cogs_journal_id
        events.append((order, 2, sale.pk, sale, sale.quantity))

    negative_target = Decimal("0.00")
    negative_date = lot.ownership_date
    for _, kind, _, row, quantity in sorted(events):
        target = pool.take(quantity)
        if kind == 1:
            negative_target += target
            negative_date = max(negative_date, row.receipt_date)
            continue
        if kind == 0:
            movement = row.stock_movement
            booked = costs._net_credit(document.valuation_adjustments.filter(
                adjustment_type__in=("TRANSIT_RECEIPT", "CLAIM_RECEIPT"), movement=movement,
            ), costs.TRANSIT_ACCOUNT)
            if target != booked:
                receipt_changes[movement.pk] = target - booked
                post("RECEIPT", movement, resolve_warehouse_account(row.warehouse), transit, target - booked)
        else:
            booked = costs._sale_layer_amount(document, row.sale_line_id)
            post("SALE", None, cogs, transit, target - booked, sale_line_id=row.sale_line_id,
                 effective=row.cogs_journal.posting_date)
            returned_shares.update(costs._returned_shares(row, target))
        prior_negative -= booked

    if pool.used + lot.remaining_quantity != units or prior_negative < 0 or (prior_negative and not negative):
        raise costs.LandedCostPostingError("Transit freight and ownership history do not reconcile.")
    post("NEGATIVE", None, cogs, transit, negative_target - prior_negative, effective=negative_date)
    if costs._TransitCostPool._prior_credits(allocation, lot) != pool.released:
        raise costs.LandedCostPostingError("Transit freight credits do not reconcile after supplier return.")
    return returned_shares, receipt_changes


def _reprice_stock(lot, document, post, baseline, revised, returned_shares, receipt_changes):
    """Follow the changed warehouse cost through the existing chronological AVCO replay."""
    if baseline == revised and not returned_shares and not receipt_changes:
        return
    allowed = NegativeCOGSReceiptAllocation.objects.filter(
        obligation__product_id=lot.product_id, receipt_movement__product_id=lot.product_id,
    ).values_list("obligation__movement_id", flat=True)
    movements, before, after, _, _, transfers = costs._simulate_product(
        lot.product_id, baseline, revised, lot.ownership_date, allowed_negative_issue_ids=allowed,
    )
    cogs = costs._account(costs.COGS_ACCOUNT)
    # Follow the exact signed journal changes as well as the 4dp rates.
    # The last outflow in each stock cycle carries its remaining cents.
    changes = defaultdict(Decimal)
    for movement in movements:
        pk = movement.pk
        if movement.movement_date < lot.ownership_date:
            continue
        kind = movement.movement_type
        warehouse = movement.warehouse_id
        if pk in receipt_changes:
            changes[warehouse] += receipt_changes[pk]
        if kind == MovementType.SALES_RETURN:
            if pk in returned_shares:
                prior = costs._net_credit(costs._return_layers(document, [pk]), costs.COGS_ACCOUNT)
                delta = returned_shares[pk] - prior
            else:
                delta = costs._q2(after[pk]["inbound"]) - costs._q2(before[pk]["inbound"])
            if delta:
                changes[warehouse] += delta
                post("RETURN", movement, resolve_warehouse_account(movement.warehouse), cogs, delta)
            continue
        if movement.quantity >= 0:
            continue
        if after[pk]["quantity"] <= 0:
            delta = changes[warehouse]
        else:
            delta = costs._q2(after[pk]["relief"]) - costs._q2(before[pk]["relief"])
        changes[warehouse] -= delta
        if not delta:
            continue
        source = resolve_warehouse_account(movement.warehouse)
        if kind == MovementType.TRANSFER_OUT:
            receipt_changes[transfers[pk].pk] = delta
            post("TRANSFER", movement, resolve_warehouse_account(transfers[pk].warehouse), source, delta)
        elif kind == MovementType.SALES_ISSUE:
            costs._issue_adjustment_type(movement, allow_allocation=True)
            post("ISSUE", movement, cogs, source, delta)
        elif kind == MovementType.PURCHASE_RETURN:
            # A different purchase may share this AVCO. Its own claim must
            # stay at its source price even as the stock relief changes.
            inventory, _, returned = costs._movement_return_context(movement)
            if (not inventory or not returned or inventory.source_movement_id not in before
                    or before[inventory.source_movement_id]["unit"] != after[inventory.source_movement_id]["unit"]):
                raise costs.LandedCostPostingError("Cannot trace a dependent warehouse purchase return.")
            post("STOCK_RETURN", movement, cogs, source, delta)
        else:
            raise costs.LandedCostPostingError("Cannot trace a dependent Transit stock adjustment.")


def reprice_transit_freight(*, lot, claim, actor):
    """Run after updating claim status and owned units, before committing the claim."""
    active = list(LandedCostAllocation.objects.filter(
        purchase_line__product_id=lot.product_id,
        cost_document__status=LandedCostStatus.POSTED, cost_document__reversal__isnull=True,
    ).select_related("cost_document__journal_entry", "purchase_line").order_by("cost_document__cost_date", "id"))
    layers = [a for a in active if a.purchase_line_id == lot.purchase_line_id]
    if not layers:
        return
    units = costs._good_quantity_for_line(lot.purchase_line, lot=lot)
    if units <= 0:
        raise costs.LandedCostPostingError("Resolve the posted freight before returning all Transit units.")
    for layer in layers:
        source = layer.cost_document.journal_entry
        if (source is None or source.status != "POSTED" or source.source_type != "LANDED_COST"
                or source.source_id != layer.cost_document.document_number
                or source.afn_total != layer.cost_document.afn_amount):
            raise costs.LandedCostPostingError("Inconsistent Transit freight source journal.")
    if units == lot.remaining_quantity:
        return  # No release to a warehouse or Transit sale yet.
    undo = claim.status == PurchaseReturnStatus.REVERSED
    old_units = units - claim.quantity if undo else units + claim.quantity
    if not 0 < old_units <= lot.original_quantity:
        raise costs.LandedCostPostingError("Invalid previous good quantity for Transit freight.")
    event = f"LOT:{lot.pk}:CLAIM:{claim.pk}:{claim.status}"
    line_ids = {row.purchase_line_id for row in active} | costs._posted_loss_line_ids([lot.product_id])
    lines = list(PurchaseLine.objects.filter(pk__in=line_ids).select_related("purchase"))
    denominator = {lot.purchase_line_id: old_units}
    baseline = costs._extra_cost_map(lines, active, lock=False, denominator_by_line_id=denominator)
    total = sum(layer.afn_amount for layer in layers)
    changed = Decimal("0.00")
    for allocation in layers:
        document = allocation.cost_document

        def post(kind, movement, debit, credit, amount, *, sale_line_id=None, effective=None):
            if not amount:
                return
            ref = f"SALE:{sale_line_id}:{event}" if sale_line_id else event
            if movement:
                ref += f":MOVEMENT:{movement.pk}"
                effective = movement.movement_date
            costs._post_adjustment(
                document=document, adjustment_type=f"CLAIM_{kind}", reference=ref, movement=movement,
                debit_account=debit, credit_account=credit, amount=amount,
                posting_day=max(claim.return_date, document.cost_date, effective), actor=actor,
            )

        returned_shares, receipt_changes = _reprice_dispositions(lot, allocation, units, post)
        # Round the combined rate once. Each document owns its marginal
        # change and the last replay ends at exactly the live AVCO basis.
        changed += allocation.afn_amount
        rate_delta = costs._q4(changed / units + (total - changed) / old_units) - costs._q4(total / old_units)
        revised = costs._extra_cost_map(
            lines, active, lock=False, denominator_by_line_id=denominator,
            extra_delta_by_line_id={lot.purchase_line_id: rate_delta},
        )
        _reprice_stock(lot, document, post, baseline, revised, returned_shares, receipt_changes)
        baseline = revised
