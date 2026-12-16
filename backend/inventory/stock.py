"""Derived stock + AVCO (Phase 6.1) — movement history is the ONLY truth.

- ``stock_for``: SUM of signed quantities per (Product, Warehouse) (§8).
- ``avco_for``: chronological replay with the mandatory zero-stock
  reset (§16/§17): when running quantity reaches zero (or below via an
  OUT leg), the running cost basis is discarded — no hidden remainder
  ever carries into a new cycle. While quantity is positive, OUT legs
  relieve cost at the running 4dp AVCO (exact division, then Half-Up);
  an IN leg arriving while quantity is negative first fills the hole,
  and only the surplus above zero establishes a new basis at the
  receipt's own unit cost. Returns None when quantity is zero or
  negative (no known cost basis → manual temporary cost, §18).
"""

from decimal import Decimal

from django.db.models import Sum

from core.money import quantize_half_up

from .models import StockMovement

AVCO_DECIMALS = 4


def movements_for(product, warehouse, *, as_of=None):
    """Kardex-ordered posted movements through the optional inclusive date."""
    rows = StockMovement.objects.filter(product=product, warehouse=warehouse)
    if as_of is not None:
        rows = rows.filter(movement_date__lte=as_of)
    return rows.order_by("movement_date", "id")


def stock_for(product, warehouse, *, as_of=None):
    """Integer stock derived from immutable movements (§11), optionally as of date."""
    total = movements_for(product, warehouse, as_of=as_of).aggregate(
        total=Sum("quantity")
    )["total"]
    return int(total or 0)


def avco_for(product, warehouse, *, as_of=None):
    """4dp AVCO in AFN, including posted late landed-cost valuation layers."""
    quantity, cost = valuation_for(product, warehouse, as_of=as_of)
    if quantity <= 0:
        return None
    return quantize_half_up(cost / quantity, AVCO_DECIMALS)


class HistoricalValuationError(ValueError):
    pass


def valuation_for(product, warehouse, *, as_of=None):
    """Return quantity and unrounded AFN cost basis from the canonical replay."""
    from purchases.landed_cost_posting import effective_valuation_for_product_warehouse

    if as_of is not None:
        from purchases.models import LandedCostAllocation, LandedCostStatus
        from goods_in_transit.models import TransitLossEvent, TransitLossValuationStatus
        # The current landed-cost replay does not expose effective historical
        # layers. Fail closed for a date whose valuation would require them.
        active_layers = LandedCostAllocation.objects.filter(
            purchase_line__product=product, cost_document__status=LandedCostStatus.POSTED,
            cost_document__reversal__isnull=True,
        )
        losses = TransitLossEvent.objects.filter(lot__product=product)
        later_movements = StockMovement.objects.filter(product=product, movement_date__gt=as_of).exists()
        if (active_layers.filter(cost_document__cost_date__gt=as_of).exists()
                or (later_movements and (
                    active_layers.exists() or losses.filter(valuation_status=TransitLossValuationStatus.POSTED).exists()
                ))
                or losses.filter(loss_date__gt=as_of).exists()
                or losses.filter(valuation_reversal__reversal_date__gt=as_of).exists()):
            raise HistoricalValuationError("Historical landed-cost/loss replay is required before posting.")
    layered = effective_valuation_for_product_warehouse(product, warehouse)
    if layered is not None:
        return layered

    quantity = 0
    cost = Decimal("0")
    legs = movements_for(product, warehouse, as_of=as_of).values(
        "quantity", "unit_cost_afn"
    )
    for leg in legs.iterator():
        units = leg["quantity"]
        unit_afn = leg["unit_cost_afn"]
        if units > 0:
            if quantity >= 0:
                quantity += units
                cost += units * unit_afn
            else:
                quantity += units
                if quantity > 0:
                    cost = quantity * unit_afn
                else:
                    cost = Decimal("0")
        else:
            taken = -units
            if quantity > 0:
                average = quantize_half_up(cost / quantity, AVCO_DECIMALS)
                cost -= min(taken, quantity) * average
                quantity -= taken
                if quantity <= 0:
                    cost = Decimal("0")
                elif cost < 0:
                    # Rounding dust only (relief at rounded AVCO can
                    # overshoot by a fraction of a fils); never a real
                    # negative basis.
                    cost = Decimal("0")
            else:
                quantity -= taken
    return quantity, cost
