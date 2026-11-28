import csv
import hmac
import re
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError

from currencies.models import Currency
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


class Command(BaseCommand):
    help = "Record a business digest on the source or compare a prepared isolated replacement."

    def add_arguments(self, parser):
        parser.add_argument("--actor-username", required=True)
        parser.add_argument("--cash-bank-evidence", metavar="CSV",
                            help="Independently counted cash and bank totals at the recovery point")
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--record-source", action="store_true")
        mode.add_argument("--compare-isolated-replacement", metavar="SOURCE_SHA256")

    def handle(self, *args, **options):
        require_active_gm(options["actor_username"])
        if options["record_source"]:
            if options["cash_bank_evidence"]:
                raise CommandError("Cash/bank comparison requires the replacement mode")
            self.stdout.write(source_financial_digest())
            return
        expected = options["compare_isolated_replacement"]
        if not re.fullmatch("[0-9a-f]{64}", expected):
            raise CommandError("Expected an independently retained source SHA-256")
        report = collect_replacement_financial_report(source_isolated=True)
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
