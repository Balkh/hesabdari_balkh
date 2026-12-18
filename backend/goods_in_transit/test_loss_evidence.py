"""Final loss amounts must reconcile at each destination and to the invoice."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from accounting.models import JournalEntry
from accounting.services import reverse_journal
from currencies.models import Currency
from inventory.models import StockMovement
from inventory.stock import stock_for
from purchases.landed_cost_posting import (
    LandedCostPostingError, post_landed_cost, reverse_transit_loss_valuation,
)
from purchases.landed_cost_services import create_landed_cost_draft
from purchases.models import PurchaseDeliveryMode
from purchases.services import (
    PurchaseValidationError, create_purchase, post_purchase, post_transit_purchase_return,
    reverse_purchase_return,
)
from sales.models import PaymentMode, SalesChannel
from sales.services import create_sale, finalize_sale
from security.audit_chain import verify_audit_chain

from .models import TransitLossEvent, TransitPurchaseCompletion
from .services import TransitValidationError, complete_transit_purchase, receive_transit, record_transit_loss
from .transit_loss_valuation_tests import _TransitLossFixture


class TransitLossEvidenceTests(_TransitLossFixture, TestCase):
    def _invoice(self, *, rate="1", lines=1, discount="1"):
        currency = self.afn if rate == "1" else Currency.objects.create(code="USD", name="Dollar")
        purchase = create_purchase(
            supplier=self.supplier, purchase_date=self.day, currency=currency, warehouse=self.warehouse,
            lines=[{"product": self.product, "quantity": 3, "unit_price": "100"} for _ in range(lines)],
            discount=discount, rate=rate, rate_date=self.day, delivery_mode=PurchaseDeliveryMode.IN_TRANSIT,
            user=self.user, document_number="PI-EVIDENCE",
        )
        post_purchase(purchase=purchase, user=self.user)
        return list(purchase.transit_lots.order_by("purchase_line_id"))

    def _receive(self, lot, quantity, key):
        return receive_transit(lot=lot, quantity=quantity, receipt_date=self.day,
                               user=self.user, idempotency_key=key)

    def _claim(self, lot, quantity=1):
        return post_transit_purchase_return(
            purchase=lot.purchase, transit_lot=lot, quantity=quantity, return_date=self.day,
            reason="Supplier disputed", user=self.user, idempotency_key="supplier-claim",
        )

    def _complete(self, lot, user=None):
        return complete_transit_purchase(
            purchase=lot.purchase, completion_date=self.day, reason="Trips checked",
            user=user or self.user, idempotency_key="complete",
        )

    def _loss(self, lot, user=None):
        return record_transit_loss(
            lot=lot, quantity=1, loss_date=self.day, reason="One lost",
            user=user or self.user, idempotency_key=f"loss-{lot.pk}",
        )

    def _sell_one(self, lot):
        sale = create_sale(
            customer=self.customer, sale_date=self.day, currency=self.afn,
            channel=SalesChannel.WHOLESALE, payment_mode=PaymentMode.CREDIT,
            lines=[{"product": self.product, "unit": self.uom, "quantity": 1,
                    "unit_price": "15000", "transit_lot": lot}], user=self.user,
        )
        finalize_sale(sale=sale, user=self.user)
        return sale.lines.get().transit_allocation

    def _cost(self, lot):
        return create_landed_cost_draft(
            document_number="LC-EVIDENCE", payee=self.supplier, cost_date=self.day,
            currency=self.afn, amount="0.04", exchange_rate="1", rate_date=self.day,
            category="FREIGHT", purchase_line_ids=[lot.purchase_line_id],
            user=self.user, idempotency_key="freight",
        )

    def test_split_trips_do_not_create_cogs_without_a_sale(self):
        lot, = self._invoice()
        first = self._receive(lot, 1, "trip-1")
        second = self._receive(lot, 1, "trip-2")
        self._complete(lot)
        event = self._loss(lot)
        self.assertEqual(self._balance("1430"), 0)
        self.assertEqual(self._balance("1410"), Decimal("299"))
        self.assertEqual(self._balance("5100"), 0)
        for trip in (first, second):
            adjustment = event.valuation_adjustments.get(movement=trip.stock_movement)
            self.assertEqual(trip.journal_entry.afn_total + adjustment.amount_afn, Decimal("149.50"))
        self.assertEqual(self._loss(lot).pk, event.pk)
        reverse_transit_loss_valuation(loss_event=event, reversal_date=self.day, reason="Correction",
                                       user=self.user, idempotency_key="undo-loss")
        self.assertEqual(self._balance("1430"), Decimal("99.67"))
        self.assertEqual(self._balance("1410"), Decimal("199.33"))
        self.assertTrue(verify_audit_chain()["valid"])

    def test_foreign_sale_and_receipt_each_reach_their_actual_share_with_freight(self):
        lot, = self._invoice(rate="70")
        freight = post_landed_cost(cost_document=self._cost(lot), user=self.user)
        receipt = self._receive(lot, 1, "trip")
        sale = self._sell_one(lot)
        claim = self._claim(lot)
        self._receive(lot, 1, "custody")
        reverse_purchase_return(claim, reason="Rejected", user=self.user, idempotency_key="undo")
        self._complete(lot)
        event = self._loss(lot)
        self.assertEqual(event.final_unit_cost_afn, Decimal("10465.02"))
        # Both units cost the same after loss even though the original trips
        # carried USD 99.67 and 99.66 at the frozen exchange rate.
        for kind, base in (("TRANSIT_RECEIPT", receipt.journal_entry), ("TRANSIT_SALE", sale.cogs_journal)):
            prior = freight.valuation_adjustments.get(adjustment_type=kind).amount_afn
            adjustment = event.valuation_adjustments.get(adjustment_type=kind)
            self.assertEqual(base.afn_total + prior + adjustment.amount_afn, Decimal("10465.02"), kind)
        self._assert_journals_balanced()
        self.assertTrue(verify_audit_chain()["valid"])

    def test_multi_line_fx_uses_the_single_posted_invoice_equivalent(self):
        first, second = self._invoice(lines=2, rate="70.0050", discount="2")
        trips = [self._receive(lot, 2, f"trip-{lot.pk}") for lot in (first, second)]
        self._complete(first)
        # Finalize in reverse order. The allocation must follow invoice order.
        events = [self._loss(lot) for lot in (second, first)]
        released = sum(t.journal_entry.afn_total for t in trips)
        released += sum(e.valuation_adjustments.get().amount_afn for e in events)
        self.assertEqual(released, first.journal_entry.afn_total)
        self.assertEqual(events[1].final_unit_cost_afn, Decimal("10465.7500"))
        self.assertEqual(events[0].final_unit_cost_afn, Decimal("10465.7450"))

    def test_reversed_purchase_cannot_fund_receipt_claim_or_freight(self):
        lot, = self._invoice()
        cost = self._cost(lot)
        reverse_journal(lot.journal_entry, "Wrong invoice", self.user)
        count = JournalEntry.objects.count()
        with self.assertRaises(TransitValidationError):
            self._receive(lot, 1, "trip")
        with self.assertRaises(PurchaseValidationError):
            self._claim(lot)
        with self.assertRaises(LandedCostPostingError):
            post_landed_cost(cost_document=cost, user=self.user)
        self.assertEqual(JournalEntry.objects.count(), count)
        self.assertFalse(StockMovement.objects.exists())
        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 3)

    def test_reversed_trip_prevents_completion(self):
        lot, = self._invoice()
        trip = self._receive(lot, 2, "trip")
        reverse_journal(trip.journal_entry, "Wrong receipt", self.user)
        with self.assertRaises(TransitValidationError):
            self._complete(lot)
        self.assertFalse(TransitPurchaseCompletion.objects.exists())

    def test_completion_cannot_be_reused_with_unreceived_customer_units(self):
        lot, = self._invoice()
        self._receive(lot, 1, "trip")
        self._complete(lot)
        self._sell_one(lot)
        count = JournalEntry.objects.count()
        with self.assertRaises(TransitValidationError):
            self._loss(lot)
        self.assertFalse(TransitLossEvent.objects.exists())
        self.assertEqual(JournalEntry.objects.count(), count)
        self.assertEqual(stock_for(self.product, self.warehouse), 1)

    def test_loss_cannot_precede_the_physical_evidence(self):
        lot, = self._invoice()
        self.day += timedelta(days=2)
        self._receive(lot, 2, "trip")
        self._complete(lot)
        self.day -= timedelta(days=1)
        with self.assertRaises(TransitValidationError):
            self._loss(lot)
        self.assertFalse(TransitLossEvent.objects.exists())

    def test_another_actor_cannot_reuse_completion_or_loss_keys(self):
        lot, = self._invoice()
        other = get_user_model().objects.create_user("other-loss-user")
        self._receive(lot, 2, "trip")
        self._complete(lot)
        with self.assertRaises(TransitValidationError):
            self._complete(lot, user=other)
        self._loss(lot)
        with self.assertRaises(TransitValidationError):
            self._loss(lot, user=other)

    def test_reversed_freight_cannot_fund_a_loss(self):
        lot, = self._invoice()
        cost = post_landed_cost(cost_document=self._cost(lot), user=self.user)
        self._receive(lot, 2, "trip")
        self._complete(lot)
        reverse_journal(cost.journal_entry, "Incorrect cost", self.user)
        count = JournalEntry.objects.count()
        with self.assertRaises(TransitValidationError):
            self._loss(lot)
        self.assertFalse(TransitLossEvent.objects.exists())
        self.assertEqual(JournalEntry.objects.count(), count)

    def test_an_already_reversed_adjustment_is_not_compensated_twice(self):
        lot, = self._invoice()
        self._receive(lot, 2, "trip")
        self._complete(lot)
        loss = self._loss(lot)
        reverse_journal(loss.valuation_adjustments.get().journal_entry, "Reversed separately", self.user)
        count = JournalEntry.objects.count()
        with self.assertRaises(LandedCostPostingError):
            reverse_transit_loss_valuation(loss_event=loss, reversal_date=self.day, reason="Correction",
                                           user=self.user, idempotency_key="undo-loss")
        self.assertEqual(JournalEntry.objects.count(), count)
        loss.refresh_from_db()
        lot.refresh_from_db()
        self.assertEqual(loss.valuation_status, "POSTED")
        self.assertEqual(lot.remaining_quantity, 0)

    def test_loss_reversal_retry_belongs_to_original_actor(self):
        lot, = self._invoice()
        self._receive(lot, 2, "trip")
        self._complete(lot)
        loss = self._loss(lot)
        kwargs = dict(loss_event=loss, reversal_date=self.day, reason="Correction", idempotency_key="undo-loss")
        first = reverse_transit_loss_valuation(user=self.user, **kwargs)
        self.assertEqual(first.pk, reverse_transit_loss_valuation(user=self.user, **kwargs).pk)
        other = get_user_model().objects.create_user("other-reversal-user")
        with self.assertRaises(LandedCostPostingError):
            reverse_transit_loss_valuation(user=other, **kwargs)

    def test_loss_after_negative_issue_uses_actual_cogs_adjustment_cents(self):
        sale = create_sale(
            customer=self.customer, sale_date=self.day, currency=self.afn,
            channel=SalesChannel.WHOLESALE, payment_mode=PaymentMode.CREDIT,
            lines=[{"product": self.product, "unit": self.uom, "quantity": 1,
                    "unit_price": "150", "allocations": [{"warehouse": self.warehouse, "quantity": 1}]}],
            user=self.user,
        )
        finalize_sale(sale=sale, user=self.user, acknowledge_negative=True, temporary_unit_cost="90")
        lot, = self._invoice()
        self._receive(lot, 2, "trip")
        self.assertEqual(self._balance("5100"), Decimal("99.67"))
        self.assertEqual(self._balance("1410"), Decimal("99.66"))
        self._complete(lot)
        self._loss(lot)
        self.assertEqual(stock_for(self.product, self.warehouse), 1)
        self.assertEqual(self._balance("5100"), Decimal("149.50"))
        self.assertEqual(self._balance("1410"), Decimal("149.50"))
        self.assertEqual(self._balance("1430"), 0)

    def test_reversed_freight_is_not_released_on_the_next_trip_or_sale(self):
        lot, = self._invoice()
        cost = post_landed_cost(cost_document=self._cost(lot), user=self.user)
        reverse_journal(cost.journal_entry, "Incorrect cost", self.user)
        count = JournalEntry.objects.count()
        with self.assertRaisesRegex(LandedCostPostingError, "freight source"):
            self._receive(lot, 1, "trip")
        with self.assertRaisesRegex(LandedCostPostingError, "freight source"):
            self._sell_one(lot)
        self.assertFalse(StockMovement.objects.exists())
        self.assertFalse(cost.valuation_adjustments.exists())
        self.assertEqual(JournalEntry.objects.count(), count)
        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 3)

    def test_custody_only_trip_checks_the_sale_journal(self):
        lot, = self._invoice()
        self._receive(lot, 2, "company")
        sale = self._sell_one(lot)
        reverse_journal(sale.cogs_journal, "Sale error", self.user)
        with self.assertRaises(TransitValidationError):
            self._receive(lot, 1, "custody")
        self.assertEqual(lot.receipts.count(), 1)
        self.assertEqual(stock_for(self.product, self.warehouse), 2)
