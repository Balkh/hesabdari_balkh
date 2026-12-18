"""Conservation of freight when the supplier claim changes the good units."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from accounting.models import Account, JournalEntry
from inventory.models import StockMovement, WarehouseInventoryAccount
from inventory.services import transfer_stock
from inventory.stock import avco_for, stock_for
from purchases.landed_cost_posting import LandedCostPostingError, post_landed_cost
from purchases.landed_cost_reversal import reverse_landed_cost
from purchases.landed_cost_services import create_landed_cost_draft
from purchases.models import PurchaseReturn
from purchases.services import PurchaseValidationError, post_transit_purchase_return, reverse_purchase_return
from sales.models import PaymentMode, SalesChannel
from sales.returns_services import create_sales_return, reverse_sales_return
from sales.services import create_sale, finalize_sale, finalize_warehouse_check, prepare_warehouse_check
from security.audit_chain import verify_audit_chain
from warehouses.services import create_warehouse

from .services import receive_transit
from .transit_loss_valuation_tests import _TransitLossFixture


class _FreightFixture(_TransitLossFixture):
    def setUp(self):
        super().setUp()
        self.lot = self._lot(self._purchase("PI-CLAIM", quantity=10))

    def _freight(self, amount="30", key="F1"):
        draft = create_landed_cost_draft(
            document_number=f"LC-{key}", payee=self.supplier, cost_date=self.day,
            currency=self.afn, amount=amount, exchange_rate="1", rate_date=self.day,
            category="FREIGHT", purchase_line_ids=[self.lot.purchase_line_id],
            user=self.user, idempotency_key=f"cost-{key}",
        )
        return post_landed_cost(cost_document=draft, user=self.user)

    def _receive(self, units, key="trip"):
        return receive_transit(lot=self.lot, quantity=units, receipt_date=self.day,
                               user=self.user, idempotency_key=key)

    def _claim(self, units, key="claim"):
        return post_transit_purchase_return(
            purchase=self.lot.purchase, transit_lot=self.lot, quantity=units,
            return_date=self.day, reason="Rejected at origin", user=self.user, idempotency_key=key,
        )

    def _undo(self, claim, key="undo-claim"):
        return reverse_purchase_return(claim, reason="Correct claim", user=self.user, idempotency_key=key)

    def _sale(self, units, *, transit):
        allocation = ({"transit_lot": self.lot} if transit else
                      {"allocations": [{"warehouse": self.warehouse, "quantity": units}]})
        sale = create_sale(
            customer=self.customer, sale_date=self.day, currency=self.afn,
            channel=SalesChannel.WHOLESALE, payment_mode=PaymentMode.CREDIT,
            lines=[{"product": self.product, "unit": self.uom, "quantity": units,
                    "unit_price": "150", **allocation}], user=self.user,
        )
        finalize_sale(sale=sale, user=self.user)
        return sale.lines.get()

    def _balances(self, transit, stock, cogs="0", second="0"):
        for code, amount in (("1430", transit), ("1410", stock), ("5100", cogs), ("1420", second)):
            self.assertEqual(self._balance(code), Decimal(amount), code)
        self._assert_journals_balanced()
        self.assertTrue(verify_audit_chain()["valid"])


class TransitSupplierFreightTests(_FreightFixture, TestCase):
    def test_last_company_units_returned_leave_no_freight_in_transit(self):
        cost = self._freight()
        receipt = self._receive(6)
        original = cost.valuation_adjustments.get()
        self._balances("412", "618")
        claim = self._claim(4)
        self.assertEqual(claim.amount, Decimal("400"))
        self.assertEqual(self._balance("2110"), Decimal("630"))
        self.assertEqual(avco_for(self.product, self.warehouse), Decimal("105.0000"))
        self._balances("0", "630")
        original.refresh_from_db()
        self.assertEqual(original.amount_afn, Decimal("18"))
        self.assertEqual(receipt.stock_movement.unit_cost, Decimal("100"))
        count = JournalEntry.objects.count()
        self.assertEqual(self._claim(4).pk, claim.pk)
        self.assertEqual(JournalEntry.objects.count(), count)
        self._undo(claim)
        self._balances("412", "618")
        self._receive(4, "last")
        self._balances("0", "1030")

    def test_reopen_after_freight_was_posted_to_smaller_quantity(self):
        claim = self._claim(4)
        self._receive(6)
        self._freight()
        self._balances("0", "630")
        self._undo(claim)
        self._balances("412", "618")
        self._receive(1, "next")
        self._balances("309", "721")
        self._receive(3, "last")
        self._balances("0", "1030")

    def test_multiple_claims_reallocate_only_net_cents_and_compose_with_loss(self):
        self._freight("1.01")
        self._receive(3)
        self._freight("0.99", "F2")
        first = self._claim(2)
        self._balances("501.25", "300.75")
        self._claim(3, "another")
        self._balances("200.80", "301.20")
        self._undo(first)
        # The invoices release 3/7 separately: 1.01 -> 0.43 and 0.99 -> 0.42.
        self._balances("401.15", "300.85")
        self._receive(3, "next")
        self._record_loss_after_completion(lot=self.lot, quantity=1, loss_date=self.day,
                                           reason="One unit lost", idempotency_key="loss")
        # Seven units paid for: 700 + 2 freight capitalized over six survivors.
        self._balances("0", "702")
        self.assertEqual(avco_for(self.product, self.warehouse), Decimal("117.0000"))

    def test_warehouse_sale_and_transfer_follow_revised_avco(self):
        self._freight()
        self._receive(6)
        self._sale(2, transit=False)
        dest = create_warehouse(name="Claim destination", user=self.user)
        WarehouseInventoryAccount.objects.create(warehouse=dest, account=Account.objects.get(code="1420"))
        transfer_stock(product=self.product, source_warehouse=self.warehouse, destination_warehouse=dest,
                       quantity=1, movement_date=self.day, reference="TR-CLAIM", description="Transfer",
                       user=self.user, idempotency_key="claim-transfer")
        self._balances("412", "309", "206", "103")
        claim = self._claim(4)
        self._balances("0", "315", "210", "105")
        self.assertEqual(avco_for(self.product, dest), Decimal("105.0000"))
        self._undo(claim)
        self._balances("412", "309", "206", "103")
        self.assertEqual(stock_for(self.product, dest), 1)

    def test_transit_sale_and_customer_return_use_reallocated_freight(self):
        self._freight()
        line = self._sale(2, transit=True)
        self._receive(4)
        claim = self._claim(4)
        self._balances("0", "420", "210")
        self._receive(2, "custody")
        check = prepare_warehouse_check(sale_line=line, warehouse=self.warehouse, quantity=2,
                                        number="WC-CLAIM")
        finalize_warehouse_check(check=check, user=self.user)
        returned = create_sales_return(sale_line=line, warehouse=self.warehouse, quantity=1,
                                       return_date=self.day, reason="Customer returned", user=self.user,
                                       idempotency_key="claim-sales-return")
        self._balances("0", "525", "105")
        self._undo(claim)
        self._balances("412", "515", "103")
        reverse_sales_return(returned, reversal_date=self.day, reason="Correction", user=self.user,
                             idempotency_key="undo-customer")
        self._balances("412", "412", "206")
        self._receive(4, "last")
        self._balances("0", "824", "206")

    def test_zero_survivors_require_resolving_freight_first(self):
        cost = self._freight()
        count = JournalEntry.objects.count()
        with self.assertRaisesRegex(PurchaseValidationError, "freight"):
            self._claim(10)
        self.assertEqual(JournalEntry.objects.count(), count)
        self.assertFalse(PurchaseReturn.objects.exists())
        reverse_landed_cost(cost_document=cost, reversal_date=self.day, reason="Freight cancelled",
                            user=self.user, idempotency_key="cancel-cost")
        self._claim(10)
        self._balances("0", "0")
        with self.assertRaises(LandedCostPostingError):
            self._freight(key="invalid")
        self._balances("0", "0")

    def test_failure_of_freight_adjustment_rolls_back_the_claim(self):
        self._freight()
        self._receive(6)
        count = JournalEntry.objects.count()
        with patch("purchases.landed_cost_posting._post_adjustment", side_effect=RuntimeError("injected")):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self._claim(4)
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.remaining_quantity, 4)
        self.assertEqual(JournalEntry.objects.count(), count)
        self.assertEqual(StockMovement.objects.count(), 1)
        self.assertFalse(PurchaseReturn.objects.exists())
        self._claim(4)
        self._balances("0", "630")

    def test_repriced_freight_follows_all_sold_units_to_cogs(self):
        self._freight("1.01")
        self._freight("0.99", "F2")
        self._receive(3)
        self._sale(3, transit=False)
        self._balances("701.40", "0", "300.60")
        claim = self._claim(3)
        self.assertEqual(stock_for(self.product, self.warehouse), 0)
        self._balances("401.15", "0", "300.85")
        self._undo(claim)
        self._balances("701.40", "0", "300.60")

    def test_reversal_does_not_backdate_freight_before_receipt_or_cost(self):
        claim = self._claim(4)
        self.day += timedelta(days=2)
        self._receive(6)
        self.day += timedelta(days=1)
        cost = self._freight()
        self._undo(claim)
        correction = cost.valuation_adjustments.get(adjustment_type="CLAIM_RECEIPT")
        self.assertEqual(correction.journal_entry.posting_date, cost.cost_date)
        self._balances("412", "618")

    def test_late_cost_can_be_reversed_with_its_supplier_adjustments(self):
        self._receive(6)
        cost = self._freight()
        claim = self._claim(4)
        self._balances("0", "630")
        reverse_landed_cost(cost_document=cost, reversal_date=self.day, reason="Freight cancelled",
                            user=self.user, idempotency_key="cancel-prior-cost")
        self._balances("0", "600")
        self._undo(claim)
        self._balances("400", "600")

    def test_a_reversed_source_cannot_fund_a_new_freight_adjustment(self):
        from accounting.services import reverse_journal

        cost = self._freight()
        self._receive(6)
        reverse_journal(cost.journal_entry, "Invalid cost", self.user)
        count = JournalEntry.objects.count()
        with self.assertRaisesRegex(PurchaseValidationError, "freight source"):
            self._claim(4)
        self.assertEqual(JournalEntry.objects.count(), count)
        self.assertFalse(PurchaseReturn.objects.exists())

    def test_closed_cost_period_rolls_back_the_supplier_reversal(self):
        from fiscal_periods.services import PeriodValidationError, close_period, create_period

        original = self.day
        claim = self._claim(4)
        self._receive(6)
        self.day += timedelta(days=1)
        self._freight()
        create_period(name="Claim open", start_date=original, end_date=original, user=self.user)
        closed = create_period(name="Freight closed", start_date=self.day, end_date=self.day, user=self.user)
        close_period(closed, user=self.user, reason="Closed for reconciliation")
        count = JournalEntry.objects.count()
        with self.assertRaises(PeriodValidationError):
            self._undo(claim)
        self.lot.refresh_from_db()
        claim.refresh_from_db()
        self.assertEqual(self.lot.remaining_quantity, 0)
        self.assertEqual(claim.status, "POSTED")
        self.assertEqual(JournalEntry.objects.count(), count)
        self._balances("0", "630")

    def test_cost_reversal_cannot_predate_the_claim_adjustment(self):
        self._receive(6)
        cost = self._freight()
        self.day += timedelta(days=1)
        self._claim(4)
        count = JournalEntry.objects.count()
        with self.assertRaisesRegex(LandedCostPostingError, "valuation adjustment"):
            reverse_landed_cost(cost_document=cost, reversal_date=cost.cost_date, reason="Correct freight",
                                user=self.user, idempotency_key="undo-freight")
        self.assertEqual(JournalEntry.objects.count(), count)
        self._balances("0", "630")
        reverse_landed_cost(cost_document=cost, reversal_date=self.day, reason="Correct freight",
                            user=self.user, idempotency_key="undo-freight")
        self._balances("0", "600")
