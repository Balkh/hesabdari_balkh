"""Resolve navigable documents from immutable journal relationships."""
from collections import defaultdict

from django.db.models import F, Q

from accounting.models import JournalEntry
from purchases.models import (
    Purchase, PurchaseDeliveryMode, PurchaseFinancialPosting, PurchaseReturn, PurchaseStatus, SupplierRefund,
)
from purchases.posting import workflow_posting_exists
from purchases.review import can_view_purchase
from sales.evidence import SALE_VIEW
from sales.models import Sale, SaleStatus
from security.authorization import has_live_unscoped_grant
from security.master_visibility import keeper_limited


_REFUND_TYPES = {"SUPPLIER_REFUND", "SUPPLIER_REFUND_CROSS_CURRENCY"}
_PURCHASE_TYPES = {"PURCHASE", "PURCHASE_RETURN", *_REFUND_TYPES}


def _purchase_documents(party, journals):
    purchases = Purchase.objects.filter(
        workflow_posting_exists(), supplier=party, status=PurchaseStatus.POSTED, posted_at__isnull=False,
        delivery_mode=PurchaseDeliveryMode.IMMEDIATE,
    )
    postings = PurchaseFinancialPosting.objects.filter(
        journal_entry_id__in=journals["PURCHASE"], approval__purchase__in=purchases,
        approval__version=F("approval__purchase__submitted_version"), approval__revocation__isnull=True,
    )
    links = dict(postings.values_list("journal_entry_id", "approval__purchase_id"))
    returned = PurchaseReturn.objects.filter(
        supplier=party, purchase__in=purchases, inventory_return__isnull=False,
    )
    links.update(returned.filter(journal_entry_id__in=journals["PURCHASE_RETURN"]).values_list(
        "journal_entry_id", "purchase_id",
    ))
    refund_journals = set().union(*(journals[kind] for kind in _REFUND_TYPES))
    for journal_id, claim_id, purchase_id in SupplierRefund.objects.filter(
        Q(journal_entry_id__in=refund_journals) | Q(cross_currency_refund__claim_journal_id__in=refund_journals),
        purchase_return__in=returned,
    ).values_list("journal_entry_id", "cross_currency_refund__claim_journal_id", "purchase_return__purchase_id"):
        for candidate in (journal_id, claim_id):
            if candidate in refund_journals:
                links[candidate] = purchase_id
    return links


def ledger_source_documents(party, rows, *, actor):
    """Resolve only openable documents for this party and the visible page."""
    source_types = {row["source_type"] for row in rows}
    allowed = set()
    if source_types & _PURCHASE_TYPES and can_view_purchase(actor):
        allowed.update(_PURCHASE_TYPES)
    if "SALE" in source_types and not keeper_limited(actor) and has_live_unscoped_grant(actor, SALE_VIEW):
        allowed.add("SALE")
    entries = {row["journal_entry_id"]: row["source_type"] for row in rows if row["source_type"] in allowed}
    if not entries:
        return {}
    originals = {
        journal_id: reverses_id or journal_id
        for journal_id, reverses_id in JournalEntry.objects.filter(pk__in=entries).values_list("pk", "reverses_id")
    }
    journals = defaultdict(set)
    for journal_id, original_id in originals.items():
        journals[entries[journal_id]].add(original_id)
    targets = {}
    if allowed & _PURCHASE_TYPES:
        targets.update({journal_id: ("purchases", pk) for journal_id, pk in _purchase_documents(party, journals).items()})
    if "SALE" in allowed:
        sales = Sale.objects.filter(
            journal_entry_id__in=journals["SALE"], customer=party, status=SaleStatus.FINALIZED, finalized_at__isnull=False,
            commercial_approvals__version=F("submitted_version"), commercial_approvals__revocation__isnull=True,
        ).values_list("journal_entry_id", "pk")
        targets.update({journal_id: ("sales", pk) for journal_id, pk in sales})
    return {
        journal_id: {"domain": targets[original_id][0], "id": targets[original_id][1]}
        for journal_id, original_id in originals.items() if original_id in targets
    }
