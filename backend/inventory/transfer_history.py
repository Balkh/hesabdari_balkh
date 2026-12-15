"""Resolve posted transfer pairs through the shared transfer journal."""
from collections import defaultdict

from .models import MovementType, StockMovement, TRANSFER_SOURCE_TYPE


TRANSFER_TYPES = (MovementType.TRANSFER_OUT, MovementType.TRANSFER_IN)


def posted_transfer_pairs(journal_ids):
    records = StockMovement.objects.filter(
        journal_entry_id__in=journal_ids,
        journal_entry__source_type=TRANSFER_SOURCE_TYPE,
        movement_type__in=TRANSFER_TYPES,
    ).order_by().values(
        "id", "journal_entry_id", "movement_type", "warehouse_id", "product_id",
        "movement_date", "quantity", "reference", "description",
    )
    by_journal = defaultdict(list)
    for record in records:
        by_journal[record["journal_entry_id"]].append(record)

    pairs = {}
    for journal_id, legs in by_journal.items():
        if len(legs) != 2:
            continue
        by_direction = {leg["movement_type"]: leg for leg in legs}
        outgoing = by_direction.get(MovementType.TRANSFER_OUT)
        incoming = by_direction.get(MovementType.TRANSFER_IN)
        if (outgoing and incoming
                and outgoing["warehouse_id"] != incoming["warehouse_id"]
                and outgoing["quantity"] == -incoming["quantity"]
                and all(outgoing[field] == incoming[field] for field in (
                    "product_id", "movement_date", "reference", "description",
                ))):
            pairs[journal_id] = (outgoing, incoming)
    return pairs
