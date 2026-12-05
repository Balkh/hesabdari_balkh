"""Warehouse checks for posted, allocated ordinary sales."""
from django.db import transaction
from django.db.models import Exists, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from accounting.models import JournalStatus
from core.dates import gregorian_to_jalali
from documents.services import next_document_number

from .models import CheckStatus, SaleCommercialApproval, SaleLine, SaleLineWarehouseAllocation, SaleStatus, SaleType, WarehouseCheck
from .services import finalize_warehouse_check, prepare_warehouse_check


class WarehouseCheckConflict(RuntimeError):
    pass


def with_checked_quantity(allocations):
    checks = WarehouseCheck.objects.filter(
        sale_id=OuterRef("sale_line__sale_id"), sale_line_id=OuterRef("sale_line_id"),
        warehouse_id=OuterRef("warehouse_id"), status=CheckStatus.FINALIZED, reversal__isnull=True,
    ).order_by().values("sale_line_id", "warehouse_id").annotate(total=Sum("quantity")).values("total")
    return allocations.annotate(checked_quantity=Coalesce(Subquery(checks), Value(0)))


def issueable_allocations(warehouse_id):
    approval = SaleCommercialApproval.objects.filter(
        sale_id=OuterRef("sale_line__sale_id"), version=OuterRef("sale_line__sale__submitted_version"),
        revocation__isnull=True,
    )
    return SaleLineWarehouseAllocation.objects.filter(
        Exists(approval), warehouse_id=warehouse_id, warehouse__is_active=True,
        sale_line__sale__status=SaleStatus.FINALIZED, sale_line__sale__sale_type=SaleType.AVAILABLE,
        sale_line__sale__finalized_at__isnull=False, sale_line__sale__journal_entry__status=JournalStatus.POSTED,
        sale_line__transit_lot__isnull=True, stock_movement__isnull=False, cogs_journal__status=JournalStatus.POSTED,
    ).exclude(sale_line__sale__submitted_version="")


@transaction.atomic
def issue_sale_warehouse_check(*, warehouse_id, allocation_id, quantity, actor):
    allocations = issueable_allocations(warehouse_id).filter(pk=allocation_id)
    line_id = allocations.values_list("sale_line_id", flat=True).first()
    if line_id is None:
        raise WarehouseCheckConflict("The posted allocation is unavailable in this warehouse.")
    # Capacity is shared by every custody action on this line. Read it again after taking its lock.
    SaleLine.objects.select_for_update().get(pk=line_id)
    allocation = with_checked_quantity(allocations).select_related("sale_line__sale").first()
    if allocation is None or quantity > allocation.quantity - allocation.checked_quantity:
        raise WarehouseCheckConflict("This warehouse no longer has the requested quantity available for a check.")

    year = int(gregorian_to_jalali(allocation.sale_line.sale.sale_date).split("/")[0])
    number = next_document_number("WC", year)
    while WarehouseCheck.objects.filter(number=number).exists():
        number = next_document_number("WC", year)
    check = prepare_warehouse_check(sale_line=line_id, warehouse=warehouse_id, quantity=quantity,
                                    number=number, user=actor)
    return finalize_warehouse_check(check=check, user=actor)
