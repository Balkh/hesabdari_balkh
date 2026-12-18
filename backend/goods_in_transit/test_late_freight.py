"""Late freight must follow actual receipt credits through the warehouse ledger."""
from unittest.mock import patch

from django.test import TestCase

from accounting.models import Account, JournalEntry
from accounting.services import reverse_journal
from inventory.models import WarehouseInventoryAccount
from inventory.services import transfer_stock
from inventory.stock import stock_for
from purchases import landed_cost_posting
from purchases.landed_cost_posting import LandedCostPostingError, post_landed_cost
from purchases.landed_cost_reversal import reverse_landed_cost
from purchases.landed_cost_services import create_landed_cost_draft
from sales.models import PaymentMode, SalesChannel
from sales.returns_services import create_sales_return, reverse_sales_return
from sales.services import create_sale, finalize_sale, finalize_warehouse_check, prepare_warehouse_check
from warehouses.services import create_warehouse

from .test_supplier_freight import _FreightFixture


class LateFreightTests(_FreightFixture, TestCase):
    def _draft(self, amount="0.05"):
        return create_landed_cost_draft(
            document_number="LC-TEST", payee=self.supplier, cost_date=self.day,
            currency=self.afn, amount=amount, exchange_rate="1", rate_date=self.day,
            category="FREIGHT", purchase_line_ids=[self.lot.purchase_line_id],
            user=self.user, idempotency_key="late-freight",
        )

    def _transfer(self, units):
        dest = create_warehouse(name="Second warehouse", user=self.user)
        WarehouseInventoryAccount.objects.create(warehouse=dest, account=Account.objects.get(code="1420"))
        transfer_stock(product=self.product, source_warehouse=self.warehouse, destination_warehouse=dest,
                       quantity=units, movement_date=self.day, reference="TR-FREIGHT", description="Transfer",
                       user=self.user, idempotency_key="freight-transfer")
        return dest

    def test_split_sales_clear_warehouse_without_spending_unreceived_freight(self):
        self._receive(3)
        for _ in range(3):
            self._sale(1, transit=False)
        cost = self._freight("0.05")
        self.assertEqual(stock_for(self.product, self.warehouse), 0)
        self._balances("700.03", "0", "300.02")
        self.assertFalse(cost.valuation_adjustments.filter(adjustment_type="ROUNDING_RESIDUAL").exists())
        count = JournalEntry.objects.count()
        self.assertEqual(post_landed_cost(cost_document=cost, user=self.user).pk, cost.pk)
        self.assertEqual(JournalEntry.objects.count(), count)
        self._receive(7, "last-trip")
        self._balances("0", "700.03", "300.02")

    def test_small_sale_preserves_the_negative_fraction_from_rounding_up(self):
        self._receive(10)
        for units in (3, 1, 3):
            self._sale(units, transit=False)
        self._freight("0.02")
        # 7/10 of 0.02 is 0.014, so 0.01 still belongs to the remaining stock.
        self._balances("0", "300.01", "700.01")

    def test_last_transfer_carries_only_the_unspent_receipt_cents(self):
        self._receive(3)
        self._sale(1, transit=False)
        self._sale(1, transit=False)
        dest = self._transfer(1)
        cost = self._freight("0.05")
        self.assertEqual(stock_for(self.product, dest), 1)
        self._balances("700.03", "0", "200.01", "100.01")
        reverse_landed_cost(cost_document=cost, reversal_date=self.day, reason="Correction",
                            user=self.user, idempotency_key="undo")
        self._balances("700", "0", "200", "100")

    def test_next_stock_cycle_does_not_inherit_the_prior_cent(self):
        self._receive(1)
        self._sale(1, transit=False)
        self._receive(1, "trip-2")
        self._sale(1, transit=False)
        self._receive(1, "trip-3")
        self._freight("0.05")
        self._balances("700.03", "100.01", "200.01")

    def test_two_costs_do_not_spend_the_same_cent_twice(self):
        self._receive(3)
        self._sale(1, transit=False)
        self._sale(2, transit=False)
        self._freight("0.01")
        self._freight("0.01", "F2")
        # Each source document releases 0.00 on the first 3/10 units.
        self._balances("700.02", "0", "300")
        self._receive(7, "last")
        self._balances("0", "700.02", "300")

    def test_late_freight_cannot_rely_on_a_reversed_receipt(self):
        receipt = self._receive(3)
        reverse_journal(receipt.journal_entry, "Incorrect receipt", self.user)
        self._assert_rejected(self._draft())

    def test_late_freight_cannot_rely_on_a_reversed_transit_sale(self):
        line = self._sale(3, transit=True)
        reverse_journal(line.transit_allocation.cogs_journal, "Incorrect sale", self.user)
        self._assert_rejected(self._draft())

    def test_split_warehouse_invoice_traces_each_cost_to_its_own_issue(self):
        self._receive(6)
        dest = self._transfer(3)
        sale = create_sale(
            customer=self.customer, sale_date=self.day, currency=self.afn,
            channel=SalesChannel.WHOLESALE, payment_mode=PaymentMode.CREDIT,
            lines=[{"product": self.product, "unit": self.uom, "quantity": 6,
                    "unit_price": "150", "allocations": [
                        {"warehouse": wh, "quantity": 3} for wh in (self.warehouse, dest)
                    ]}], user=self.user,
        )
        finalize_sale(sale=sale, user=self.user)
        cost = self._freight("0.05")
        self._balances("400.02", "0", "600.03", "0")
        self.assertEqual(cost.valuation_adjustments.filter(adjustment_type="SALES_ISSUE").count(), 2)

    def test_reversed_warehouse_sale_is_not_valid_cost_evidence(self):
        self._receive(3)
        line = self._sale(3, transit=False)
        reverse_journal(line.warehouse_allocations.get().cogs_journal, "Incorrect issue", self.user)
        self._assert_rejected(self._draft())

    def _return(self, line, key):
        return create_sales_return(
            sale_line=line, warehouse=self.warehouse, quantity=1, return_date=self.day,
            reason="Customer returned", user=self.user, idempotency_key=key,
        )

    def _deliver(self, line):
        check = prepare_warehouse_check(sale_line=line, warehouse=self.warehouse, quantity=1,
                                        number="WC-FREIGHT")
        finalize_warehouse_check(check=check, user=self.user)

    def test_customer_return_restores_only_the_cents_of_its_own_sale(self):
        self._receive(3)
        self._sale(1, transit=False)
        line = self._sale(1, transit=False)
        self._deliver(line)
        self._return(line, "return")
        self._freight("0.05")
        self._balances("700.03", "200.01", "100.01")

    def test_corrected_return_can_reuse_the_original_share_only_once(self):
        self._receive(3)
        line = self._sale(1, transit=False)
        self._deliver(line)
        returned = self._return(line, "return")
        reverse_sales_return(returned, reversal_date=self.day, reason="Correction",
                             user=self.user, idempotency_key="undo-customer")
        self._return(line, "replacement")
        self._freight("0.05")
        self._balances("700.03", "300.02")

    def test_active_customer_return_needs_its_original_posted_cogs_journal(self):
        self._receive(3)
        line = self._sale(1, transit=False)
        self._deliver(line)
        returned = self._return(line, "return")
        reverse_journal(returned.cogs_journal, "Wrong return", self.user)
        self._assert_rejected(self._draft())

    def test_fully_sold_lot_leaves_no_freight_on_either_asset(self):
        self._receive(10)
        for _ in range(10):
            self._sale(1, transit=False)
        self._freight("0.04")
        self._balances("0", "0", "1000.04")

    def _assert_rejected(self, cost):
        count = JournalEntry.objects.count()
        with self.assertRaises(LandedCostPostingError):
            post_landed_cost(cost_document=cost, user=self.user)
        cost.refresh_from_db()
        self.assertEqual(cost.status, "DRAFT")
        self.assertIsNone(cost.journal_entry_id)
        self.assertFalse(cost.valuation_adjustments.exists())
        self.assertEqual(JournalEntry.objects.count(), count)

    def _omit_adjustment(self, kind):
        draft = self._draft()
        original = landed_cost_posting._post_adjustment

        def omit(**kwargs):
            if kwargs["adjustment_type"] != kind:
                return original(**kwargs)

        with patch.object(landed_cost_posting, "_post_adjustment", side_effect=omit):
            self._assert_rejected(draft)
        post_landed_cost(cost_document=draft, user=self.user)

    def test_missing_receipt_adjustment_rolls_back_the_whole_cost(self):
        self._receive(3)
        self._omit_adjustment("TRANSIT_RECEIPT")
        self._balances("700.03", "300.02")

    def test_missing_cogs_adjustment_rolls_back_the_whole_cost(self):
        self._receive(3)
        self._sale(1, transit=False)
        self._omit_adjustment("SALES_ISSUE")
        self._balances("700.03", "200.01", "100.01")
