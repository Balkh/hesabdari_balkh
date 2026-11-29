"""Local read-only financial report for an unpublished replacement database.

Not a posting engine, source snapshot, proof of physical custody, or permission
to publish. Existing AVCO and party reconciliation contracts remain authoritative.
"""
import hashlib
import json
from contextlib import contextmanager
from collections import defaultdict
from decimal import Decimal, localcontext
from types import SimpleNamespace

from django.contrib.sessions.models import Session
from django.apps import apps
from django.db import connection, transaction
from django.db.models import F, Sum

from sales.models import NegativeCOGSObligation
from security.models import AuditAction, AuditEvent

from accounting.balances import EFFECTIVE_STATUSES, normal_balance_of
from accounting.models import JournalLine
from core.money import fx_equivalent, line_total, quantize_half_up
from inventory.models import StockMovement, WarehouseInventoryAccount
from inventory.stock import AVCO_DECIMALS, valuation_for
from party_ledger.ledger import reconcile_party_ledger
from party_ledger.models import PARTY_LEDGER_ACCOUNTS
from security.audit_chain import assert_audit_trigger_schema, has_verified_replacement_preparation
from security.emergency_owner_key_service import get_current_gm_for_local_operation
from security.mfa_models import SecurityLoginSession
from security.recovery_readiness import RecoveryReconciliationError
from security.replacement_identity import _require_staging
from security.local_console import require_local_console


def _money(value):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise RecoveryReconciliationError("non-decimal financial report value")
    return format(value, ".2f")


def _totals(debit, credit, normal):
    return {"debit": _money(debit), "credit": _money(credit),
            "balance": _money(debit - credit if normal == "DEBIT" else credit - debit)}


# Only business tables belong here. Recovery deliberately changes authentication
# and audit rows. Include drafts, historical rows, references and posting inputs.
BUSINESS_APPS = (
    "accounting", "allocations", "cash_accounts", "categories", "core", "currencies",
    "customer_custody", "documents", "exchange_houses", "fiscal_periods",
    "goods_in_transit", "inventory", "parties", "party_ledger", "payments",
    "products", "purchases", "sales", "supplier_advances", "uom", "warehouses",
)


def business_record_digests():
    def encoded(row):
        return (json.dumps(row, default=str, sort_keys=True, separators=(",", ":"),
                           allow_nan=False) + "\n").encode("utf-8")

    tables = {}
    for label in BUSINESS_APPS:
        for model in apps.get_app_config(label).get_models():
            fields = [f.attname for f in model._meta.concrete_fields]
            digest = hashlib.sha256(encoded(fields))
            count = 0
            rows = model._base_manager.order_by("pk").values_list(*fields)
            for row in rows.iterator(chunk_size=1000):
                digest.update(encoded(row))
                count += 1
            tables[model._meta.label_lower] = {"rows": count, "sha256": digest.hexdigest()}
    return tables


@contextmanager
def _report_snapshot():
    with transaction.atomic(durable=True), localcontext() as ctx:
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        ctx.prec = 60
        yield


def source_financial_digest():
    """Record this digest independently at the selected source recovery point."""
    from django.conf import settings
    if getattr(settings, "ERP_OFFLINE_REPLACEMENT_STAGING", False):
        raise RecoveryReconciliationError("source evidence requires the source profile")
    require_local_console()
    with _report_snapshot():
        return financial_digest(_financial_report())


@contextmanager
def financial_backup_snapshot():
    """Hold a source report and physical backup on the same committed snapshot."""
    from django.conf import settings
    if getattr(settings, "ERP_OFFLINE_REPLACEMENT_STAGING", False):
        raise RecoveryReconciliationError("source evidence requires the source profile")
    require_local_console()
    if connection.vendor == "sqlite" and str(connection.transaction_mode).upper() != "IMMEDIATE":
        raise RecoveryReconciliationError("financial backup requires SQLite IMMEDIATE transaction mode")
    with _report_snapshot():
        report = _financial_report()
        snapshot_id = None
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_export_snapshot()")
                snapshot_id = cursor.fetchone()[0]
        elif connection.vendor != "sqlite":
            raise RecoveryReconciliationError("unsupported financial backup engine")
        yield {"financial_report_schema": report["schema"],
               "financial_report_sha256": financial_digest(report)}, snapshot_id


def financial_digest(report):
    data = json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def collect_replacement_financial_report(*, source_isolated, expected_report=None, expected_checkpoint=None):
    """Read prepared staging data; optionally compare an independent report.

    The expected report, if supplied, must be the full same-schema business
    report independently retained at the selected recovery point. Comparing
    a newly computed report to itself is NOT independent evidence.
    """
    _require_staging(source_isolated)
    with _report_snapshot():
        gm = get_current_gm_for_local_operation().user
        assert_audit_trigger_schema()
        if not has_verified_replacement_preparation(gm, expected_checkpoint=expected_checkpoint):
            raise RecoveryReconciliationError("replacement identity preparation is not verified for the selected checkpoint")
        if SecurityLoginSession.objects.filter(revoked_at__isnull=True).exists() or Session.objects.exists():
            raise RecoveryReconciliationError("replacement report requires no historical or live sessions")

        report = _financial_report()
        if expected_report is not None and expected_report != report:
            raise RecoveryReconciliationError("replacement financial report differs from independent report")
        return report


def _financial_report():
    accounts = defaultdict(lambda: [Decimal("0"), Decimal("0"), 0])
    parties = defaultdict(lambda: [Decimal("0"), Decimal("0"), 0])
    currency_totals = defaultdict(lambda: [Decimal("0"), Decimal("0")])
    unknown = unattributed = 0
    lines = JournalLine.objects.filter(entry__status__in=EFFECTIVE_STATUSES).order_by("pk").values_list(
        "entry__currency__code", "account__code", "account__account_type",
        "debit", "credit", "party_ledger_attribution__party_id",
    )
    for currency, code, kind, debit, credit, party_id in lines.iterator(chunk_size=1000):
        if currency is None:
            unknown += 1
        totals = accounts[currency, code, kind]
        totals[0] += debit
        totals[1] += credit
        totals[2] += 1
        currency_totals[currency][0] += debit
        currency_totals[currency][1] += credit
        if code in PARTY_LEDGER_ACCOUNTS:
            if party_id is None:
                unattributed += 1
            else:
                totals = parties[currency, code, kind, party_id]
                totals[0] += debit
                totals[1] += credit
                totals[2] += 1
        elif party_id is not None:
            raise RecoveryReconciliationError("unexpected party attribution account")

    def order(key):
        return (key[0] is None, key[0] or "", *key[1:])

    trial = []
    for currency in sorted(currency_totals, key=lambda c: (c is None, c or "")):
        debit, credit = currency_totals[currency]
        if debit != credit:
            raise RecoveryReconciliationError("currency-separated trial balance is not balanced")
        trial.append({"currency": currency, "debit": _money(debit), "credit": _money(credit)})
    account_rows = []
    for (currency, code, kind), (debit, credit, count) in sorted(accounts.items(), key=lambda item: order(item[0])):
        normal = normal_balance_of(SimpleNamespace(code=code, account_type=kind))
        account_rows.append({"currency": currency, "account_code": code, "normal_balance": normal,
                             **_totals(debit, credit, normal), "line_count": count})
    party_rows = []
    for (currency, code, kind, party_id), (debit, credit, count) in sorted(parties.items(), key=lambda item: order(item[0])):
        normal = normal_balance_of(SimpleNamespace(code=code, account_type=kind))
        party_rows.append({"currency": currency, "party_id": party_id,
                           "balance_type": str(PARTY_LEDGER_ACCOUNTS[code]),
                           **_totals(debit, credit, normal), "line_count": count})
    controls = []
    for currency in sorted(c for c in currency_totals if c is not None):
        canonical = reconcile_party_ledger(currency=currency)
        controls.append({"currency": currency, "reconciled": canonical["reconciled"],
                         "accounts": [{k: _money(v) if isinstance(v, Decimal) else v
                                       for k, v in row.items()} for row in canonical["accounts"]]})

    stock_rows = []
    mappings = dict(WarehouseInventoryAccount.objects.values_list("warehouse_id", "account__code"))
    inventory_codes = {"1410", "1420"} | set(mappings.values())
    inventory_basis = defaultdict(Decimal)
    incomplete = set()
    for old, new in AuditEvent.objects.filter(entity="WarehouseInventoryAccount", action=AuditAction.UPDATE).values_list("previous_state", "new_state"):
        for state in (old, new):
            code = state["account_code"]
            incomplete.add(code)
            inventory_codes.add(code)
    unresolved = NegativeCOGSObligation.objects.filter(resolved_quantity__lt=F("original_quantity"))
    for warehouse in unresolved.values_list("warehouse_id", flat=True).distinct():
        incomplete.add(mappings.get(warehouse))
    unmapped = set()
    stock = StockMovement.objects.values("product_id", "warehouse_id").annotate(
        quantity=Sum("quantity")
    ).order_by("product_id", "warehouse_id")
    for row in stock:
        quantity = int(row["quantity"])
        replay_quantity, basis = valuation_for(row["product_id"], row["warehouse_id"])
        if replay_quantity != quantity:
            raise RecoveryReconciliationError("stock replay quantity differs from movement total")
        average = quantize_half_up(basis / quantity, AVCO_DECIMALS) if quantity > 0 else None
        warehouse = row["warehouse_id"]
        code = mappings.get(warehouse)
        if code is None:
            unmapped.add(warehouse)
        else:
            inventory_basis[code] += basis
            if quantity < 0 or code == "1430":
                incomplete.add(code)
        stock_rows.append({"product_id": row["product_id"], "warehouse_id": row["warehouse_id"],
                           "basis_afn": format(basis, "f"), "quantity": quantity,
                           "avco_afn": None if average is None else format(average, ".4f"),
                           # This is an extension of rounded AVCO, not the
                           # exact accounting carrying basis or GL tie-out.
                           "rounded_avco_extension_afn": None if average is None else _money(line_total(quantity, average))})

    ledger = defaultdict(Decimal)
    warehouse_lines = JournalLine.objects.filter(
        entry__status__in=EFFECTIVE_STATUSES, account__code__in=inventory_codes
    ).order_by("pk").values_list("account__code", "debit", "credit", "entry__currency__code",
                                "entry__rate", "entry__rate_date", "entry__rate_direction",
                                "entry__total_debit", "entry__afn_total")
    for code, debit, credit, currency, rate, day, direction, total, afn_total in warehouse_lines.iterator():
        if (not currency or rate is None or rate <= 0 or day is None
                or direction != f"{currency}->AFN" or currency == "AFN" and rate != 1
                or afn_total != fx_equivalent(total, rate)):
            incomplete.add(code)
            continue
        signed = debit - credit
        value = fx_equivalent(signed, rate)
        # Only the journal-wide AFN equivalent is posted. A fractional cent
        # on a partial line has no independently stored allocation.
        if abs(signed) != total and value != signed * rate:
            incomplete.add(code)
        ledger[code] += value

    tie_out = []
    for code in sorted(inventory_codes):
        gl = ledger[code]
        basis = quantize_half_up(inventory_basis[code], 2)
        comparable = not unmapped and code not in incomplete
        tie_out.append({"account_code": code, "stock_basis_afn": _money(basis),
                        "ledger_afn": _money(gl), "comparable": comparable,
                        "difference_afn": _money(basis - gl) if comparable else None})
    report = {"schema": "hesabdari.replacement-financial.v3",
              "trial_by_currency": trial, "account_balances": account_rows,
              "party_balances": party_rows, "party_control_totals": controls,
              "stock_and_avco": stock_rows, "warehouse_gl": tie_out,
              "unmapped_warehouse_ids": sorted(unmapped),
              "unknown_currency_lines": unknown, "unattributed_party_lines": unattributed}
    report["business_record_digests"] = business_record_digests()
    return report
