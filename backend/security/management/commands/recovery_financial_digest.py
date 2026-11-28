import hmac
import re

from django.core.management.base import BaseCommand, CommandError

from security.management.commands._backup_command_support import require_active_gm
from security.replacement_financial import (
    collect_replacement_financial_report, financial_digest, source_financial_digest,
)


class Command(BaseCommand):
    help = "Record a business digest on the source or compare a prepared isolated replacement."

    def add_arguments(self, parser):
        parser.add_argument("--actor-username", required=True)
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--record-source", action="store_true")
        mode.add_argument("--compare-isolated-replacement", metavar="SOURCE_SHA256")

    def handle(self, *args, **options):
        require_active_gm(options["actor_username"])
        if options["record_source"]:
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
        self.stdout.write("Source business digest matched and warehouse and party controls passed.")
