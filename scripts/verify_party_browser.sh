#!/usr/bin/env bash
# Disposable, loopback-only real browser verification. Never point at a live ERP.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
EVIDENCE="${RUNNER_TEMP:-$WORK}/party-browser-evidence"
mkdir -p "$EVIDENCE"
PY="$ROOT/backend/.venv/bin/python"
cleanup() {
  for pid in "${VITE_PID:-}" "${DJANGO_PID:-}"; do
    if [ -n "$pid" ]; then kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; fi
  done
  rm -rf "$WORK"
}
trap cleanup EXIT
export ERP_BROWSER_TEST_DB="$WORK/browser.sqlite3"
export DJANGO_SETTINGS_MODULE=erp_browser_test_settings
export PYTHONPATH="$WORK:$ROOT/backend${PYTHONPATH:+:$PYTHONPATH}"
export ERP_BROWSER_EVIDENCE="$EVIDENCE"
export ERP_BROWSER_TEST_PY="$PY"
export ERP_BROWSER_GM_TOTP_FILE="$WORK/browser-gm-totp"
export ERP_BROWSER_POSTING_SEED="$WORK/browser_posting_seed.py"
export ERP_BROWSER_TRANSIT_SEED="$WORK/browser_transit_seed.py"
cat > "$WORK/erp_browser_test_settings.py" <<'PYSETTINGS'
import os
from config.settings.test import *
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3",
    "NAME": os.environ["ERP_BROWSER_TEST_DB"],
    "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 20}}}
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
# The disposable browser enters through Vite, while Django serves port 8000.
# Trust only that exact loopback frontend origin; never alter production settings.
CSRF_TRUSTED_ORIGINS = ["http://127.0.0.1:5173"]
ERP_RBAC_ENFORCEMENT = True
ERP_RBAC_ALLOW_AUTHENTICATED_ONLY = False
ERP_MFA_KEY_PROVIDER = "security.test_auth_views.StaticMFAKeyProvider"
PYSETTINGS
cat > "$ERP_BROWSER_POSTING_SEED" <<'PYPOSTING'
import os
from datetime import date
import django

assert os.environ["DJANGO_SETTINGS_MODULE"] == "erp_browser_test_settings"
django.setup()

from accounting.coa import seed_chart_of_accounts
from accounting.models import JournalEntry
from currencies.models import Currency
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from fiscal_periods.services import create_period
from inventory.models import StockMovement
from inventory.services import assign_warehouse_account, receive_stock
from parties.models import Party
from purchases.approval import approve_purchase_version
from purchases.evidence import attach_purchase_evidence
from purchases.models import PurchaseEvidenceKind
from purchases.review import purchase_review_version, submit_purchase_for_review
from purchases.services import create_purchase
from sales.models import Sale, SaleStatus
from warehouses.models import Warehouse

sale = Sale.objects.get(status=SaleStatus.APPROVED)
assert not JournalEntry.objects.exists() and not StockMovement.objects.exists()
seed_chart_of_accounts()
Currency.objects.create(code="USD", name="US Dollar")
create_period(name="Browser posting fixture", start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
assign_warehouse_account(warehouse=Warehouse.objects.get(name="Browser warehouse"), account="1410")
line = sale.lines.get()
for warehouse_name, account, cost in (
    ("Keeper assigned warehouse", "1410", "4.0000"),
    ("Restricted warehouse", "1420", "6.0000"),
):
    warehouse = Warehouse.objects.get(name=warehouse_name)
    assign_warehouse_account(warehouse=warehouse, account=account)
    receive_stock(product=line.product, warehouse=warehouse, quantity=5, unit_cost=cost, currency=sale.currency,
                  movement_date=date(2026, 1, 5), reference="Browser posting stock")
accountant = get_user_model().objects.get(username="browser-accountant")
manager = get_user_model().objects.get(username="browser-gm")
purchase = create_purchase(
    supplier=Party.objects.get(name="Browser seed"), currency=sale.currency,
    warehouse=Warehouse.objects.get(name="Browser warehouse"), purchase_date=sale.sale_date,
    lines=[{"product": line.product, "quantity": 1, "unit_price": "42.0000"}],
    document_number="PI-CANCEL-BROWSER", user=accountant,
)
version = purchase_review_version(purchase)
submit_purchase_for_review(purchase.pk, version=version, actor=accountant)
invoice_id = attach_purchase_evidence(
    purchase.pk, version=version, kind=PurchaseEvidenceKind.INVOICE, actor=accountant,
    upload=SimpleUploadedFile("فاکتور خرید لغوشده.pdf", b"%PDF-1.4\n1 0 obj\n(Cancellation fixture)\nendobj\n%%EOF\n"),
)
approve_purchase_version(purchase.pk, version=version, invoice_id=invoice_id, invoice_check="MATCHED", actor=manager)
PYPOSTING
cat > "$ERP_BROWSER_TRANSIT_SEED" <<'PYTRANSIT'
import os
from datetime import date

import django

assert os.environ["DJANGO_SETTINGS_MODULE"] == "erp_browser_test_settings"
django.setup()

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from currencies.models import Currency
from parties.services import create_party
from products.models import Product
from products.services import create_product
from purchases.approval import approve_purchase_version
from purchases.evidence import attach_purchase_evidence
from purchases.models import PurchaseDeliveryMode, PurchaseEvidenceKind
from purchases.review import purchase_review_version, submit_purchase_for_review
from purchases.services import create_purchase, post_purchase
from warehouses.models import Warehouse

original = Product.objects.get(code="BROWSER-ITEM")
operator = get_user_model().objects.get(username="browser-accountant")
manager = get_user_model().objects.get(username="browser-gm")
currency = Currency.objects.get(code="AFN")
supplier = create_party(name="Browser transit supplier", is_supplier=True, user=operator)

products = {}
for code, label, name_fa in (
    ("TRANSIT-DRY", "Transit dry goods", "کالای خشک در راه"),
    ("TRANSIT-SPARE", "Transit spare goods", "کالای دوم در راه"),
    ("TRANSIT-PRIVATE", "Unassigned transit goods", "کالای گدام دیگر"),
):
    products[code] = create_product(code=code, name=label, name_fa=name_fa, category=original.category,
                                    primary_uom=original.primary_uom, user=operator)
terms = {"supplier": supplier, "currency": currency, "purchase_date": date(2026, 1, 18),
         "delivery_mode": PurchaseDeliveryMode.IN_TRANSIT, "user": operator}
outside = create_purchase(**terms, warehouse=Warehouse.objects.get(name="Restricted warehouse"),
                          document_number="PI-TRANSIT-PRIVATE",
                          lines=[{"product": products["TRANSIT-PRIVATE"], "quantity": 9, "unit_price": "6.50"}])
post_purchase(purchase=outside, user=operator)
purchase = create_purchase(**terms, warehouse=Warehouse.objects.get(name="Keeper assigned warehouse"),
                           document_number="PI-TRANSIT-BROWSER", lines=[
                               {"product": products["TRANSIT-DRY"], "quantity": 9, "unit_price": "6.50"},
                               {"product": products["TRANSIT-SPARE"], "quantity": 4, "unit_price": "3.00"},
                           ])
version = purchase_review_version(purchase)
submit_purchase_for_review(purchase.pk, version=version, actor=operator)
invoice = attach_purchase_evidence(
    purchase.pk, version=version, kind=PurchaseEvidenceKind.INVOICE, actor=operator,
    upload=SimpleUploadedFile("transit-invoice.pdf", b"%PDF-1.4\n1 0 obj\n(Transit invoice fixture)\nendobj\n%%EOF\n"),
)
approve_purchase_version(purchase.pk, version=version, invoice_id=invoice, invoice_check="MATCHED", actor=manager)
PYTRANSIT
cd "$ROOT/backend"
"$PY" manage.py migrate --no-input > "$EVIDENCE/migrate.log" 2>&1
"$PY" manage.py shell -c '
from datetime import timedelta
import os
from pathlib import Path
from django.contrib.auth import get_user_model
from django.utils import timezone
from currencies.models import Currency
from security.mfa import totp_code
from security.mfa_service import begin_mfa_enrollment, confirm_mfa_enrollment
from security.models import GMRoleSlot, Role, UserRoleAssignment, Permission, UserPermissionOverride, UserWarehouseScope
from security.test_auth_views import StaticMFAKeyProvider
from parties.services import create_party
from warehouses.services import create_warehouse
for username, role in [("browser-accountant", "ACCOUNTANT"), ("browser-keeper", "WAREHOUSE_KEEPER")]:
    user = get_user_model().objects.create_user(username=username, password="Browser-fixture-only-2026!")
    UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code=role))
gm = get_user_model().objects.create_user(username="browser-gm", password="Browser-fixture-only-2026!")
slot = GMRoleSlot.objects.get(code="GM")
slot.assignment = UserRoleAssignment.objects.create(user=gm, role=Role.objects.get(code="GM"))
slot.save(update_fields=["assignment", "updated_at"])
provider = StaticMFAKeyProvider()
secret = begin_mfa_enrollment(gm, provider=provider)["secret"]
enrollment_time = timezone.now() - timedelta(seconds=60)
confirm_mfa_enrollment(gm, totp_code(secret, timestamp=enrollment_time.timestamp()), provider=provider, at=enrollment_time)
secret_file = Path(os.environ["ERP_BROWSER_GM_TOTP_FILE"])
secret_file.touch(mode=0o600, exist_ok=False)
secret_file.write_text(secret)
reviewer = get_user_model().objects.create_user(username="browser-reviewer", password="Browser-fixture-only-2026!")
for key in ("security.account.view_own", "sales.document.review", "purchases.document.review"):
    UserPermissionOverride.objects.create(user=reviewer, permission=Permission.objects.get(key=key), effect="ALLOW")
# Explicit test-only grants allow the accountant fixture to exercise warehouse
# mutation without bypassing the real permission resolver or GM MFA.
accountant = get_user_model().objects.get(username="browser-accountant")
keeper = get_user_model().objects.get(username="browser-keeper")
UserPermissionOverride.objects.create(user=keeper,
    permission=Permission.objects.get(key="sales.warehousecheck.issue"), effect="ALLOW")
for action in ("create", "edit", "deactivate"):
    UserPermissionOverride.objects.create(user=accountant,
        permission=Permission.objects.get(key="warehouses.warehouse." + action), effect="ALLOW")
assigned = create_warehouse(name="Keeper assigned warehouse", name_fa="گدام مجاز")
create_warehouse(name="Restricted warehouse", name_fa="گدام محدود")
UserWarehouseScope.objects.create(user=keeper, warehouse=assigned)
create_party(name="Browser seed", name_fa="آزمایش", is_supplier=True, phone="private-fixture")
Currency.objects.create(code="AFN", name="Afghani", is_base=True)
'
"$PY" manage.py runserver 127.0.0.1:8000 --noreload > "$EVIDENCE/backend.log" 2>&1 &
DJANGO_PID=$!
cd "$ROOT/frontend"
node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5173 --strictPort > "$EVIDENCE/vite.log" 2>&1 &
VITE_PID=$!
for url in http://127.0.0.1:8000/api/v1/health/ http://127.0.0.1:5173/; do
  ready=0
  for attempt in $(seq 1 60); do
    if curl --silent --fail "$url" >/dev/null; then ready=1; break; fi
    sleep 1
  done
  test "$ready" = 1
done
# Probe the real Vite -> Django HTTP boundary before the UI journey.
# No valid login credentials are sent by this preflight; no cookies or tokens
# are printed. The allowed request must reach input validation (400), while
# both security negatives must be rejected by the real CSRF guard (403).
"$PY" - <<'PYPROBE' | tee "$EVIDENCE/csrf-preflight.log"
import json
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPCookieProcessor, Request

origin = "http://127.0.0.1:5173"
jar = CookieJar()
client = build_opener(HTTPCookieProcessor(jar))
with client.open(origin + "/api/v1/security/csrf/", timeout=10) as response:
    assert response.status == 200
token = next(cookie.value for cookie in jar if cookie.name == "csrftoken")

def probe(label, request_origin, include_token, expected):
    headers = {"Content-Type": "application/json", "Origin": request_origin}
    if include_token:
        headers["X-CSRFToken"] = token
    request = Request(origin + "/api/v1/security/auth/login/", data=b"{}",
                      headers=headers, method="POST")
    try:
        response = client.open(request, timeout=10)
    except HTTPError as exc:
        response = exc
    with response:
        status = response.code
        payload = json.load(response)
    error = payload.get("error")
    message = error.get("message", "") if isinstance(error, dict) else ""
    code = error.get("code", "") if isinstance(error, dict) else error
    # Diagnostic output intentionally excludes request bodies, cookies and headers.
    print(f"{label}: HTTP {status}; code={code}; csrf_rejected={message.startswith('CSRF Failed:')}", flush=True)
    assert status == expected, f"{label}: unexpected status {status}"
    if expected == 400:
        assert error == "invalid_credentials", f"{label}: did not reach login validation"
    else:
        assert isinstance(error, dict) and code == "http_403" and message.startswith("CSRF Failed:"), f"{label}: not a CSRF rejection"

probe("trusted loopback origin and token", origin, True, 400)
probe("untrusted origin with token", "https://untrusted.invalid", True, 403)
probe("trusted origin without token", origin, False, 403)
print("REAL PROXY CSRF BOUNDARY: PASS")
PYPROBE
node tests/party-browser.mjs
cd "$ROOT/backend"
"$PY" manage.py shell -c '
import hashlib
from decimal import Decimal
from accounting.balances import account_balance
from accounting.models import Account
from customer_custody.models import CustomerCustodyEvent, CustomerOwnershipEntitlement
from parties.models import Party
from categories.models import Category
from uom.models import UnitOfMeasure
from products.models import Product
from warehouses.models import Warehouse
from accounting.models import JournalEntry
from inventory.models import StockMovement
from inventory.stock import stock_for
from goods_in_transit.models import GoodsInTransitLot, TransitReceipt
from party_ledger.models import PartyLedgerAttribution
from documents.models import DraftForm
from purchases.models import Purchase, PurchaseApprovalRevocation, PurchaseCancellation, PurchaseCommercialApproval, PurchaseEvidence, PurchaseEvidenceKind, PurchaseFinancialPosting, PurchaseReviewAssignment, PurchaseReviewReturn, PurchaseStatus
from sales.models import CheckStatus, Sale, SaleApprovalRevocation, SaleCommercialApproval, SaleEvidence, SaleLineWarehouseAllocation, SaleReviewAssignment, SaleReviewReturn, SaleStatus, WarehouseCheck, WarehouseCheckHandover
from purchases.models import PurchaseReturn, PurchaseReturnStatus, SupplierRefundStatus
from security.audit_chain import verify_audit_chain
from security.models import AuditEvent
party = Party.objects.get(name="Browser created")
assert party.name_fa == "ویرایش مرورگر" and party.is_customer and party.is_supplier and party.is_active
for model, name in [(Category, "Browser category"), (UnitOfMeasure, "Browser unit")]:
    row = model.objects.get(name=name)
    assert row.name_fa == "ویرایش دسته" and row.is_active
product = Product.objects.get(code="BROWSER-ITEM")
assert product.name == "Browser product" and product.name_fa == "کالای آزمایشی"
assert str(product.ref_purchase_price) == "123.4567" and str(product.ref_sales_price) == "345.6789"
assert product.is_active and product.category.name == "Browser category" and product.primary_uom.name == "Browser unit"
warehouse = Warehouse.objects.get(name="Browser warehouse")
assert warehouse.name_fa == "گدام آزمایشی" and warehouse.is_active
purchase = Purchase.objects.get(status=PurchaseStatus.POSTED, delivery_mode="IMMEDIATE")
assert purchase.status == PurchaseStatus.POSTED and purchase.supplier.name == "Browser seed"
assert purchase.submitted_by.username == "browser-gm" and purchase.posted_at and len(purchase.submitted_version) == 64
assert AuditEvent.objects.filter(entity="Purchase", entity_id=str(purchase.pk), reason="Submitted for review").count() == 1
assert AuditEvent.objects.filter(entity="Purchase", entity_id=str(purchase.pk), reason="Resubmitted for review").count() == 2
assert purchase.warehouse == warehouse and purchase.description == "Corrected purchase after review"
assert purchase.lines.get().quantity == 3 and str(purchase.total) == "37.04"
assert str(purchase.lines.get().unit_price) == "12.3456"
invoice = PurchaseEvidence.objects.get(purchase=purchase, kind=PurchaseEvidenceKind.INVOICE, filename="فاکتور خرید نمونه.pdf")
assert invoice.version != purchase.submitted_version and invoice.filename == "فاکتور خرید نمونه.pdf"
assert invoice.uploaded_by.username == "browser-accountant" and len(invoice.content) == invoice.size_bytes
assert AuditEvent.objects.filter(entity="PurchaseInvoice", entity_id=str(invoice.pk), action="CREATE").count() == 1
assert AuditEvent.objects.filter(entity="PurchaseInvoice", entity_id=str(invoice.pk), action="ACCESS_GRANTED").count() == 2
receipt = PurchaseEvidence.objects.get(purchase=purchase, kind=PurchaseEvidenceKind.WAREHOUSE_RECEIPT)
assert receipt.version == invoice.version and receipt.filename == "رسید گدام نمونه.pdf"
assert receipt.uploaded_by == invoice.uploaded_by and len(receipt.content) == receipt.size_bytes
assert AuditEvent.objects.filter(entity="PurchaseWarehouseReceipt", entity_id=str(receipt.pk), action="CREATE").count() == 1
assert AuditEvent.objects.filter(entity="PurchaseWarehouseReceipt", entity_id=str(receipt.pk), action="ACCESS_GRANTED").count() == 2
for entity, item in (("PurchaseInvoice", invoice), ("PurchaseWarehouseReceipt", receipt)):
    assert AuditEvent.objects.filter(entity=entity, entity_id=str(item.pk), action="ACCESS_GRANTED",
                                     user__username="browser-reviewer").count() == 1
purchase_review = PurchaseReviewAssignment.objects.get(purchase=purchase)
assert purchase_review.version == invoice.version and purchase_review.assigned_by.username == "browser-gm"
assert purchase_review.reviewer.username == "browser-reviewer" and purchase_review.reason == "Check the supplier invoice"
assert AuditEvent.objects.filter(entity="PurchaseReviewAssignment", entity_id=str(purchase_review.pk), action="CREATE").count() == 1
purchase_return = PurchaseReviewReturn.objects.get(assignment=purchase_review)
assert purchase_return.reason == "تعداد خرید را با فاکتور تأمین‌کننده برابر کنید."
assert purchase_return.submitted_by.username == "browser-accountant"
assert purchase_return.submitted_snapshot["lines"][0]["quantity"] == 2
assert purchase_return.submitted_snapshot["description"] == "Reviewed purchase draft"
approved_invoice = PurchaseEvidence.objects.get(purchase=purchase, version=purchase.submitted_version)
assert approved_invoice.kind == PurchaseEvidenceKind.INVOICE and approved_invoice.filename == "فاکتور خرید نهایی.pdf"
purchase_approval = PurchaseCommercialApproval.objects.get(purchase=purchase, version=purchase.submitted_version)
assert purchase_approval.version == purchase.submitted_version and purchase_approval.invoice_id == approved_invoice.pk
assert purchase_approval.approved_by.username == "browser-gm"
assert purchase_approval.submitted_snapshot["lines"][0]["quantity"] == 3
assert purchase_approval.submitted_snapshot["total"] == "37.04"
purchase_revocation = PurchaseApprovalRevocation.objects.get(approval__purchase=purchase)
assert purchase_revocation.approval.invoice.filename == "فاکتور خرید اصلاح شده.pdf"
assert purchase_revocation.revoked_by.username == "browser-gm" and purchase_revocation.reason == "شرایط حمل خرید باید بازبینی شود."
assert AuditEvent.objects.filter(entity="PurchaseCommercialApproval", entity_id=str(purchase_approval.pk), action="APPROVE").count() == 1
assert AuditEvent.objects.filter(entity="PurchaseCommercialApproval", entity_id=str(purchase_revocation.approval_id), action="UPDATE").count() == 1
posting = PurchaseFinancialPosting.objects.get(approval=purchase_approval)
assert posting.posted_by.username == "browser-accountant" and purchase.posted_at >= purchase_approval.approved_at
assert posting.journal_entry == JournalEntry.objects.get(source_type="PURCHASE", source_id=purchase.document_number)
assert posting.journal_entry.lines.get(account__code="1410").debit == Decimal("37.04")
assert posting.journal_entry.lines.get(account__code="2110").credit == Decimal("37.04")
assert PartyLedgerAttribution.objects.filter(party=purchase.supplier).count() == 5
original_receipt = StockMovement.objects.get(
    movement_type="PURCHASE_RECEIPT", reference=f"{purchase.document_number}:LINE:{purchase.lines.get().pk}",
)
assert original_receipt.quantity == 3 and stock_for(product, warehouse) == 3
physical_return = PurchaseReturn.objects.get(purchase=purchase)
assert physical_return.inventory_return.source_movement == original_receipt and physical_return.quantity == 1
assert physical_return.inventory_return.return_movement.quantity == -1
assert physical_return.reason == "یک قلم از خرید آسیب دیده بود." and physical_return.created_by.username == "browser-accountant"
assert physical_return.journal_entry.lines.get(account__code="2110").debit == Decimal("12.35")
assert physical_return.journal_entry.lines.get(account__code="1410").credit == Decimal("12.35")
assert AuditEvent.objects.filter(entity="PurchaseReturn", entity_id=str(physical_return.pk), action="CREATE").count() == 1
assert physical_return.status == PurchaseReturnStatus.REVERSED
reversal = physical_return.reversal
assert reversal.reason == "بازبینی رسید نشان داد قلم سالم است." and reversal.created_by.username == "browser-accountant"
assert reversal.stock_movement.quantity == 1 and reversal.stock_movement.warehouse_id == warehouse.pk
assert reversal.journal_entry.reverses == physical_return.journal_entry
assert reversal.journal_entry.lines.get(account__code="2110").credit == Decimal("12.35")
assert reversal.journal_entry.lines.get(account__code="1410").debit == Decimal("12.35")
assert AuditEvent.objects.filter(entity="PurchaseReturn", entity_id=str(physical_return.pk), action="REVERSE").count() == 1
refund = physical_return.refunds.get()
assert refund.status == SupplierRefundStatus.REVERSED
assert refund.reason == "بازپرداخت آزمایشی تأمین‌کننده." and refund.created_by.username == "browser-accountant"
assert refund.claim_amount == Decimal("7.00") and refund.refund_amount == Decimal("0.10")
assert refund.journal_entry.lines.get(account__code="1110").debit == Decimal("0.10")
assert refund.cross_currency_refund.claim_journal.lines.get(account__code="2110").credit == Decimal("7.00")
assert AuditEvent.objects.filter(entity="SupplierRefund", entity_id=str(refund.pk), action="CREATE").count() == 1
assert refund.reversal.reason == "پرداخت به اشتباه برای این برگشت ثبت شده بود."
assert refund.reversal.created_by.username == "browser-accountant"
assert refund.reversal.journal_entry.reverses == refund.cross_currency_refund.cash_journal
assert refund.reversal.journal_entry.lines.get(account__code="1110").credit == Decimal("0.10")
claim_reversal = JournalEntry.objects.get(reverses=refund.cross_currency_refund.claim_journal)
assert claim_reversal.lines.get(account__code="2110").debit == Decimal("7.00")
assert PartyLedgerAttribution.objects.get(journal_line__entry=claim_reversal).party == purchase.supplier
assert AuditEvent.objects.filter(entity="SupplierRefund", entity_id=str(refund.pk), action="REVERSE").count() == 1
purchase_post = AuditEvent.objects.get(entity="Purchase", entity_id=str(purchase.pk), action="POST")
assert purchase_post.new_state["approval_id"] == purchase_approval.pk and purchase_post.new_state["invoice_id"] == approved_invoice.pk
cancelled_purchase = Purchase.objects.get(document_number="PI-CANCEL-BROWSER")
assert cancelled_purchase.status == PurchaseStatus.CANCELLED and cancelled_purchase.posted_at is None
cancellation = PurchaseCancellation.objects.get(approval__purchase=cancelled_purchase)
assert cancellation.cancelled_by.username == "browser-accountant"
assert cancellation.reason == "تأمین‌کننده سفارش را لغو کرد."
assert cancellation.approval.version == cancelled_purchase.submitted_version
assert cancellation.approval.invoice.filename == "فاکتور خرید لغوشده.pdf"
assert not PurchaseFinancialPosting.objects.filter(approval=cancellation.approval).exists()
assert not JournalEntry.objects.filter(source_id=cancelled_purchase.document_number).exists()
assert not StockMovement.objects.filter(reference__startswith=cancelled_purchase.document_number + ":").exists()
assert AuditEvent.objects.filter(entity="PurchaseCancellation", entity_id=str(cancellation.pk), action="UPDATE").count() == 1
sale = Sale.objects.get()
assert sale.status == SaleStatus.FINALIZED and sale.customer == party
assert sale.submitted_by.username == "browser-gm" and sale.submitted_at and len(sale.submitted_version) == 64
assignment = SaleReviewAssignment.objects.get(sale=sale)
assert assignment.version != sale.submitted_version and assignment.assigned_by.username == "browser-gm"
assert assignment.reviewer.username == "browser-reviewer"
returned = SaleReviewReturn.objects.get(assignment=assignment)
assert returned.submitted_by.username == "browser-accountant"
assert returned.submitted_at < returned.returned_at < sale.submitted_at
assert returned.reason == "قیمت واحد سند را با توافق مشتری برابر کنید."
assert returned.submitted_snapshot["lines"][0]["unit_price"] == "24.5678"
invoice = SaleEvidence.objects.get(sale=sale, version=assignment.version)
assert invoice.kind == "INVOICE" and invoice.version == assignment.version
assert invoice.filename == "فاکتور فروش نمونه.pdf"
assert hashlib.sha256(bytes(invoice.content)).hexdigest() == invoice.sha256
assert AuditEvent.objects.filter(entity="SaleEvidence", entity_id=str(invoice.pk), action="ACCESS_GRANTED",
                                 user__username="browser-reviewer").exists()
revocation = SaleApprovalRevocation.objects.get(approval__sale=sale)
revoked_approval = revocation.approval
assert revoked_approval.version != sale.submitted_version and revoked_approval.approved_by.username == "browser-gm"
assert revocation.revoked_by.username == "browser-gm" and revoked_approval.approved_at < revocation.revoked_at
assert revocation.reason == "مقدار یکی از اقلام فاکتور باید اصلاح شود."
approval = SaleCommercialApproval.objects.get(sale=sale, version=sale.submitted_version)
assert approval.version == sale.submitted_version and approval.approved_by.username == "browser-gm"
assert approval.invoice.version == approval.version and approval.invoice.filename == "فاکتور اصلاح شده.pdf"
assert Decimal(approval.submitted_snapshot["total"]) == Decimal("76.50")
assert AuditEvent.objects.filter(entity="SaleCommercialApproval", action="APPROVE", entity_id=str(approval.pk)).exists()
assert sale.lines.get().unit == product.primary_uom and str(sale.lines.get().unit_price) == "25.5000"
assert DraftForm.objects.count() == 2
assert DraftForm.objects.filter(purchase=purchase, completed_at__isnull=False).exists()
source = DraftForm.objects.get(sale=sale, completed_at__isnull=False)
assert source.form["lines"][0]["unit_price"] == "23.4567"
assert sale.journal_entry.number == f"JE-{sale.document_number}"
assert JournalEntry.objects.filter(source_type="SALE").count() == 1
assert JournalEntry.objects.filter(source_type="SALES_COGS").count() == 2
assert StockMovement.objects.filter(movement_type="SALES_ISSUE").count() == 2
allocations = SaleLineWarehouseAllocation.objects.filter(sale_line__sale=sale)
assert {(row.warehouse.name, row.quantity) for row in allocations} == {("Keeper assigned warehouse", 1), ("Restricted warehouse", 2)}
transfer_journal = JournalEntry.objects.get(source_type="TRANSFER", source_id="TRF-BROWSER")
outgoing = StockMovement.objects.get(journal_entry=transfer_journal, movement_type="TRANSFER_OUT")
incoming = StockMovement.objects.get(journal_entry=transfer_journal, movement_type="TRANSFER_IN")
assert outgoing.warehouse.name == "Keeper assigned warehouse" and outgoing.quantity == -2
assert incoming.warehouse.name == "Restricted warehouse" and incoming.quantity == 2
assert transfer_journal.lines.get(account__code="1410").credit == Decimal("8.00")
assert transfer_journal.lines.get(account__code="1420").debit == Decimal("8.00")
transfer_adjustments = {outgoing.warehouse_id: outgoing.quantity, incoming.warehouse_id: incoming.quantity}
assert all(stock_for(product, row.warehouse) == 5 - row.quantity + transfer_adjustments[row.warehouse_id] for row in allocations)
assert account_balance(Account.objects.get(code="5100"))["balance"] == Decimal("16.00")
assert account_balance(Account.objects.get(code="1310"))["balance"] == Decimal("76.50")
assert PartyLedgerAttribution.objects.filter(party=party).count() == 1
assert CustomerOwnershipEntitlement.objects.filter(sale_line__sale=sale).count() == 1
check = WarehouseCheck.objects.get(sale=sale)
assert check.status == CheckStatus.FINALIZED and check.quantity == 1 and check.warehouse.name == "Keeper assigned warehouse"
assert check.stock_movement_id is None and check.cogs_journal_id is None
assert set(CustomerCustodyEvent.objects.values_list("warehouse_id", "event_type", "quantity")) == {
    (check.warehouse_id, "PLACED", 1), (check.warehouse_id, "RELEASED", 1),
}
assert AuditEvent.objects.filter(entity="WarehouseCheck", entity_id=str(check.pk), action="POST",
                                 user__username="browser-keeper").count() == 1
handover = WarehouseCheckHandover.objects.get(warehouse_check=check)
assert handover.confirmed_by.username == "browser-gm" and handover.confirmed_at >= check.finalized_at
assert AuditEvent.objects.filter(entity="WarehouseCheckHandover", entity_id=str(handover.pk), action="CREATE",
                                 user__username="browser-gm").count() == 1
assert AuditEvent.objects.filter(entity="Sale", action="POST", user__username="browser-accountant").count() == 1
lot = GoodsInTransitLot.objects.get(product__code="TRANSIT-DRY")
assert (lot.original_quantity, lot.remaining_quantity, lot.status) == (9, 4, "OPEN")
assert lot.purchase.document_number == "PI-TRANSIT-BROWSER"
transit_posting = PurchaseFinancialPosting.objects.get(approval__purchase=lot.purchase)
assert transit_posting.journal_entry == lot.journal_entry and transit_posting.posted_by.username == "browser-accountant"
assert transit_posting.journal_entry.lines.get(account__code="1430").debit == Decimal("70.50")
assert set(transit_posting.journal_entry.goods_in_transit_lots.values_list("product__code", flat=True)) == {"TRANSIT-DRY", "TRANSIT-SPARE"}
assert not StockMovement.objects.filter(product__code="TRANSIT-SPARE").exists()
assert list(lot.receipts.values_list("quantity", "company_quantity", "customer_custody_quantity")) == [(2, 2, 0), (3, 3, 0)]
assert TransitReceipt.objects.count() == 2 and stock_for(lot.product, lot.destination_warehouse) == 5
assert all(receipt.created_by.username == "browser-keeper" for receipt in lot.receipts.all())
assert verify_audit_chain()["valid"]
print("Browser persistence, exact posting effects and audit integrity: PASS")
'
