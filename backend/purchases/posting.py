"""Post the exact commercially approved purchase under its recorded delivery mode."""
from django.db import transaction
from django.db.models import Exists, OuterRef

from accounting.models import Account
from accounting.services import JournalValidationError
from fiscal_periods.services import PeriodValidationError, lock_open_posting_period
from goods_in_transit.services import TRANSIT_ACCOUNT, TransitValidationError
from inventory.models import WarehouseInventoryAccount
from inventory.services import InventoryValidationError
from party_ledger.services import PartyLedgerValidationError

from .approval import approved_purchase_terms
from .evidence import PurchaseEvidenceUnavailable, verified_purchase_invoice
from .models import Purchase, PurchaseDeliveryMode, PurchaseFinancialPosting, PurchaseStatus
from .review import PurchaseReviewConflict, PurchaseReviewForbidden, can_post_purchase
from .services import PAYABLE_ACCOUNT, PurchaseValidationError, _lock_receipt_inventory, _post_effects

POST_OPERATION = "purchases.document.financial.post"


class PurchasePostingBlocked(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def workflow_posting_exists():
    return Exists(PurchaseFinancialPosting.objects.filter(
        approval__purchase_id=OuterRef("pk"), approval__version=OuterRef("submitted_version"),
        approval__revocation__isnull=True,
    ))


def _lock_posting_setup(purchase):
    _lock_receipt_inventory(purchase)
    if purchase.delivery_mode == PurchaseDeliveryMode.IN_TRANSIT:
        inventory_id = Account.objects.get(code=TRANSIT_ACCOUNT).pk
    else:
        inventory_id = WarehouseInventoryAccount.objects.select_for_update().get(warehouse_id=purchase.warehouse_id).account_id
    payable = Account.objects.get(code=PAYABLE_ACCOUNT)
    accounts = Account.objects.select_for_update().filter(pk__in=(inventory_id, payable.pk)).order_by("pk")
    list(accounts.values_list("pk", flat=True))


@transaction.atomic
def post_approved_purchase(purchase_id, *, version, approval_id, actor):
    if not can_post_purchase(actor):
        raise PurchaseReviewForbidden()
    purchase = Purchase.objects.select_for_update().select_related("supplier", "currency").filter(pk=purchase_id).first()
    if purchase is None:
        raise PurchaseReviewForbidden()
    if (purchase.status != PurchaseStatus.APPROVED or purchase.submitted_version != version
            or purchase.posted_at is not None):
        raise PurchaseReviewConflict("Only the current approved purchase version can be posted.")
    approval = purchase.commercial_approvals.filter(pk=approval_id, version=version, revocation__isnull=True).first()
    if approval is None or approval.submitted_snapshot != approved_purchase_terms(purchase):
        raise PurchaseReviewConflict("The purchase no longer matches its active commercial approval.")
    try:
        verified_purchase_invoice(purchase, approval.invoice_id)
    except ValueError as exc:
        raise PurchaseEvidenceUnavailable() from exc
    try:
        lock_open_posting_period(purchase.purchase_date)
    except PeriodValidationError as exc:
        raise PurchasePostingBlocked("purchase_post_period", str(exc)) from exc
    try:
        _lock_posting_setup(purchase)
        return _post_effects(purchase, actor, None, approval=approval)
    except (Account.DoesNotExist, WarehouseInventoryAccount.DoesNotExist, InventoryValidationError,
            JournalValidationError, PartyLedgerValidationError, PurchaseValidationError, TransitValidationError) as exc:
        raise PurchasePostingBlocked("purchase_post_setup", "Check the purchase and its accounting setup.") from exc
