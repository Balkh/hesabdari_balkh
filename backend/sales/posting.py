"""Financial posting of an approved ordinary sale through the canonical sales engine."""
from collections import Counter, defaultdict

from django.db import transaction

from accounting.models import Account
from fiscal_periods.models import FiscalPeriod, PeriodStatus
from fiscal_periods.services import PeriodValidationError, assert_posting_date_open
from inventory.models import WarehouseInventoryAccount
from inventory.services import InventoryValidationError, resolve_warehouse_account
from inventory.stock import stock_for
from products.models import Product
from security.authorization import has_live_unscoped_grant
from security.master_visibility import keeper_limited
from warehouses.models import Warehouse

from .approval import approved_terms
from .evidence import SALE_VIEW, verified_sale_invoice
from .models import Sale, SaleStatus, SaleType
from .services import SaleReviewConflict, SaleReviewForbidden, SalesValidationError, _currency, _customer, _finalize_sale

SALE_POST = "sales.document.post"
POST_OPERATION = "sales.document.financial.post"


class SalePostingBlocked(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _lock_open_period(day):
    try:
        period = assert_posting_date_open(day)
    except PeriodValidationError as exc:
        raise SalePostingBlocked("sale_post_period", str(exc)) from exc
    if period is None:
        raise SalePostingBlocked("sale_post_period", "An open fiscal period is required for financial posting.")
    # A concurrent close may have committed while the row lock was being acquired.
    locked = FiscalPeriod.objects.select_for_update().only("status").filter(pk=period.pk).first()
    if locked is None or locked.status != PeriodStatus.OPEN:
        raise SalePostingBlocked("sale_post_period", "The fiscal period is no longer open.")


def _lock_allocated_stock(lines, rows):
    line_qty = {line["id"]: line["quantity"] for line in lines}
    line_product = {line["id"]: line["product_id"] for line in lines}
    by_line = defaultdict(list)
    allocated = Counter()
    needed = Counter()
    seen = set()
    for row in rows:
        line_id, warehouse_id, quantity = row["line_id"], row["warehouse_id"], row["quantity"]
        key = (line_id, warehouse_id)
        if line_id not in line_qty or type(quantity) is not int or quantity < 1 or key in seen:
            raise SalesValidationError("Allocate a positive quantity to each distinct warehouse of a sale line.")
        seen.add(key)
        by_line[line_id].append({"warehouse": warehouse_id, "quantity": quantity})
        allocated[line_id] += quantity
        needed[line_product[line_id], warehouse_id] += quantity
    if not line_qty or dict(allocated) != line_qty:
        raise SalesValidationError("Warehouse allocations must match the full quantity of every sale line.")

    product_ids = set(line_product.values())
    warehouse_ids = {warehouse_id for _, warehouse_id in needed}
    # Inventory services acquire products before warehouses. Lock in that order before the first journal write.
    products = {row.pk: row for row in Product.objects.select_for_update().filter(
        pk__in=product_ids, is_active=True,
    ).order_by("pk")}
    warehouses = {row.pk: row for row in Warehouse.objects.select_for_update().filter(
        pk__in=warehouse_ids, is_active=True,
    ).order_by("pk")}
    if products.keys() != product_ids or warehouses.keys() != warehouse_ids:
        raise SalePostingBlocked("sale_post_stock", "Choose active products and warehouses for every allocation.")
    if any(stock_for(products[product_id], warehouses[warehouse_id]) < quantity
           for (product_id, warehouse_id), quantity in needed.items()):
        raise SalePostingBlocked("sale_post_stock", "The selected warehouses do not have enough stock.")
    mappings = dict(WarehouseInventoryAccount.objects.select_for_update().filter(
        warehouse_id__in=warehouse_ids,
    ).order_by("warehouse_id").values_list("warehouse_id", "account_id"))
    if mappings.keys() != warehouse_ids:
        raise SalePostingBlocked("sale_post_stock", "Every allocated warehouse requires an inventory account.")
    # A remap or account deactivation cannot change the cost posting partway through a sale.
    list(Account.objects.select_for_update().filter(pk__in=mappings.values()).order_by("pk").values_list("pk", flat=True))
    try:
        for warehouse in warehouses.values():
            resolve_warehouse_account(warehouse)
    except InventoryValidationError as exc:
        raise SalePostingBlocked("sale_post_stock", str(exc)) from exc
    return by_line


@transaction.atomic
def post_approved_sale(sale_id, *, version, approval_id, allocations, actor):
    sale = Sale.objects.select_for_update().select_related("customer", "currency").filter(pk=sale_id).first()
    if (sale is None or actor is None or keeper_limited(actor)
            or not has_live_unscoped_grant(actor, SALE_POST) or not has_live_unscoped_grant(actor, SALE_VIEW)):
        raise SaleReviewForbidden("Financial posting requires the sale posting permission.")
    if sale.status != SaleStatus.APPROVED or sale.submitted_version != version:
        raise SaleReviewConflict("Only the current approved version can be posted.")
    approval = sale.commercial_approvals.filter(pk=approval_id, version=version, revocation__isnull=True).first()
    if approval is None:
        raise SaleReviewConflict("The active approval changed. Reload the approved sale.")

    terms = approved_terms(sale)
    if (sale.sale_type != SaleType.AVAILABLE or terms["allocations"]
            or any(line["transit_lot_id"] is not None for line in terms["lines"])
            or terms != approval.submitted_snapshot):
        raise SaleReviewConflict("The sale no longer matches the approved commercial version.")
    verified_sale_invoice(sale, approval.invoice_id)
    _customer(sale.customer)
    _currency(sale.currency.code)
    _lock_open_period(sale.sale_date)
    grouped = _lock_allocated_stock(terms["lines"], allocations)
    try:
        return _finalize_sale(sale=sale, user=actor, approval=approval, allocations=grouped)
    except InventoryValidationError as exc:
        raise SalePostingBlocked("sale_post_stock", str(exc)) from exc
