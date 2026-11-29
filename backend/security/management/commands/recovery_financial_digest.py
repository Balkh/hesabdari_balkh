import csv
import hmac
import re
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError

from currencies.models import Currency
from security.backup_service import BACKUP_SCHEMA, BackupError, verify_signed_checkpoint
from security.recovery_readiness import RecoveryReconciliationError
from security.management.commands._backup_command_support import require_active_gm
from security.replacement_financial import (
    collect_replacement_financial_report, financial_digest, source_financial_digest,
)


def check_cash_bank_evidence(path, account_rows, currencies):
    """Compare signed, currency-separated control totals retained by the owner."""
    expected = {(row["account_code"], row["currency"]): Decimal(row["balance"])
                for row in account_rows if row["account_code"] in {"1110", "1120"}}
    seen = set()
    try:
        with open(path, encoding="utf-8-sig", newline="") as stream:
            rows = csv.reader(stream, strict=True)
            if next(rows, None) != ["account_code", "currency", "balance"]:
                raise CommandError("Cash/bank evidence must use account_code,currency,balance")
            for line, row in enumerate(rows, start=2):
                if len(row) != 3:
                    raise CommandError(f"Invalid cash/bank evidence at line {line}")
                code, currency, amount = row
                key = code, currency
                if (code not in {"1110", "1120"} or currency not in currencies
                        or not re.fullmatch(r"-?[0-9]{1,30}(?:\.[0-9]{1,2})?", amount)
                        or key in seen):
                    raise CommandError(f"Invalid or duplicate cash/bank control at line {line}")
                seen.add(key)
                balance = Decimal(amount)
                if code == "1110" and balance < 0:
                    raise CommandError("An independent physical cash count cannot be negative")
                if balance != expected.get(key, Decimal("0")):
                    raise CommandError(f"Independent balance differs for account {code} in {currency}")
    except (OSError, UnicodeError, csv.Error):
        raise CommandError("Unable to read cash/bank evidence as UTF-8 CSV") from None
    if not seen or expected.keys() - seen:
        raise CommandError("Cash/bank evidence is empty or omits a ledger control")


def bound_financial_checkpoint(path, *, checkpoint_pin, public_pin, source_digest):
    """Authenticate exact owner-pinned manifest bytes and its financial metadata."""
    if not all(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)
               for value in (checkpoint_pin, public_pin, source_digest)):
        raise CommandError("Independent checkpoint, public key and source digest SHA-256 pins are required")
    try:
        payload = verify_signed_checkpoint(path, trusted_checkpoint_sha256=checkpoint_pin,
                                           trusted_public_sha256=public_pin)
    except BackupError as exc:
        raise CommandError(str(exc)) from None
    from django.db import connection
    count = payload.get("chain_event_count")
    last = payload.get("chain_last_event_id")
    head = payload.get("chain_head_hash")
    digest = payload.get("financial_report_sha256")
    schema = payload.get("financial_report_schema")
    if (payload.get("schema") != BACKUP_SCHEMA
            or payload.get("artifact_type") != "encrypted_database_backup"
            or payload.get("database_vendor") != connection.vendor
            or type(count) is not int or count < 0
            or "chain_last_event_id" not in payload
            or (last is not None and (type(last) is not int or last <= 0))
            or (count == 0) != (last is None)
            or not isinstance(head, str) or not re.fullmatch("[0-9a-f]{64}", head)
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
            or not isinstance(schema, str) or not schema):
        raise CommandError("Selected manifest lacks valid bound financial evidence")
    if not hmac.compare_digest(source_digest, digest):
        raise CommandError("Independent source digest differs from signed financial evidence")
    return schema, {"valid": True, "event_count": count, "head_hash": head, "last_event_id": last}


class Command(BaseCommand):
    help = "Record a business digest on the source or compare a prepared isolated replacement."

    def add_arguments(self, parser):
        parser.add_argument("--actor-username", required=True)
        parser.add_argument("--cash-bank-evidence", metavar="CSV",
                            help="Independently counted cash and bank totals at the recovery point")
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--record-source", action="store_true")
        mode.add_argument("--compare-isolated-replacement", metavar="SOURCE_SHA256",
                          help="Diagnostic comparison only; not bound evidence acceptance")
        mode.add_argument("--accept-bound-replacement", metavar="SOURCE_SHA256",
                          help="Require owner-pinned signed snapshot financial evidence")
        parser.add_argument("--checkpoint", help="Selected signed backup manifest")
        parser.add_argument("--trusted-checkpoint-sha256")
        parser.add_argument("--trusted-public-sha256")

    def handle(self, *args, **options):
        require_active_gm(options["actor_username"])
        strict = options["accept_bound_replacement"] is not None
        pins = (options["checkpoint"], options["trusted_checkpoint_sha256"], options["trusted_public_sha256"])
        if not strict and any(value is not None for value in pins):
            raise CommandError("Checkpoint evidence options require bound replacement mode")
        if options["record_source"]:
            if options["cash_bank_evidence"]:
                raise CommandError("Cash/bank comparison requires the replacement mode")
            self.stdout.write(source_financial_digest())
            return
        expected = options["accept_bound_replacement"] if strict else options["compare_isolated_replacement"]
        if not re.fullmatch("[0-9a-f]{64}", expected):
            raise CommandError("Expected an independently retained source SHA-256")
        schema = checkpoint = None
        if strict:
            if not all(pins):
                raise CommandError("Bound acceptance requires a checkpoint and both independent trust pins")
            schema, checkpoint = bound_financial_checkpoint(
                pins[0], checkpoint_pin=pins[1], public_pin=pins[2], source_digest=expected)
        try:
            report = collect_replacement_financial_report(source_isolated=True, expected_checkpoint=checkpoint)
        except RecoveryReconciliationError as exc:
            raise CommandError(str(exc)) from None
        if strict and schema != report["schema"]:
            raise CommandError("Signed financial report schema differs from replacement schema")
        if not hmac.compare_digest(expected, financial_digest(report)):
            raise CommandError("Business records differ from the independent source digest")
        for row in report["warehouse_gl"]:
            if not row["comparable"] or row["difference_afn"] != "0.00":
                raise CommandError(f"Warehouse control requires review for account {row['account_code']}"
                                   f" (AFN difference: {row['difference_afn']})")
        if (report["unknown_currency_lines"] or report["unattributed_party_lines"]
                or not all(control["reconciled"] for control in report["party_control_totals"])):
            raise CommandError("Currency or party control requires review")
        if options["cash_bank_evidence"]:
            currencies = set(Currency.objects.values_list("code", flat=True))
            check_cash_bank_evidence(options["cash_bank_evidence"], report["account_balances"], currencies)
            self.stdout.write("Independent cash/bank totals matched by account and currency.")
        self.stdout.write("Source business digest matched and warehouse and party controls passed.")
        if strict:
            self.stdout.write("Bound snapshot financial controls passed; operational acceptance remains separate.")
        else:
            self.stdout.write("Diagnostic only: independently pinned snapshot evidence was not required.")
