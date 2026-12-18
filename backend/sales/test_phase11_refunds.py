import threading
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.db import close_old_connections, connection
from django.test import SimpleTestCase, TestCase
from security.test_support import AuditTriggerAwareTransactionTestCase

from accounting.coa import seed_chart_of_accounts
from accounting.models import Account
from accounting.services import JournalValidationError
from allocations.services import allocate_payment, invoice_outstanding, reverse_allocation
from payments.services import PaymentValidationError, create_payment, reverse_payment
from categories.services import create_category
from currencies.models import Currency
from inventory.services import InventoryValidationError, assign_warehouse_account, issue_stock, receive_stock
from inventory.stock import stock_for
from parties.services import create_party
from party_ledger.ledger import party_balance
from products.services import create_product
from uom.services import create_uom
from warehouses.services import create_warehouse

from .models import PaymentMode, RefundStatus, SalesChannel, SalesReturnStatus
from .returns_services import (
    ReturnValidationError,
    _allocate_return_entitlement,
    _refund_amount,
    create_refund,
    create_sales_return,
    reverse_refund,
    reverse_sales_return,
)
from .services import (
    SalesValidationError, create_sale, finalize_sale, finalize_warehouse_check, prepare_warehouse_check,
)
from accounting.services import reverse_journal


class Phase11RefundMathTests(SimpleTestCase):
    def test_usd_entitlement_refunded_in_afn(self):
        usd = SimpleNamespace(pk=1, is_base=False, code="USD")
        afn = SimpleNamespace(pk=2, is_base=True, code="AFN")
        self.assertEqual(
            _refund_amount(Decimal("2000.00"), usd, afn, Decimal("65")),
            Decimal("130000.00"),
        )

    def test_afn_entitlement_refunded_in_usd(self):
        afn = SimpleNamespace(pk=2, is_base=True, code="AFN")
        usd = SimpleNamespace(pk=1, is_base=False, code="USD")
        self.assertEqual(
            _refund_amount(Decimal("130000.00"), afn, usd, Decimal("65")),
            Decimal("2000.00"),
        )

    def test_same_currency_refund_keeps_amount(self):
        usd = SimpleNamespace(pk=1, is_base=False, code="USD")
        self.assertEqual(
            _refund_amount(Decimal("2000.00"), usd, usd, Decimal("1")),
            Decimal("2000.00"),
        )

    def test_partial_returns_allocate_exact_full_line_value_without_rounding_leak(self):
        total = Decimal("1.00")
        first = _allocate_return_entitlement(
            net_total=total, sale_quantity=3, returned_quantity=0,
            prior_amount=Decimal("0.00"), quantity=1,
        )
        second = _allocate_return_entitlement(
            net_total=total, sale_quantity=3, returned_quantity=1,
            prior_amount=first, quantity=1,
        )
        third = _allocate_return_entitlement(
            net_total=total, sale_quantity=3, returned_quantity=2,
            prior_amount=first + second, quantity=1,
        )
        self.assertEqual([first, second, third], [
            Decimal("0.33"), Decimal("0.33"), Decimal("0.34")
        ])
        self.assertEqual(first + second + third, total)

    def test_return_entitlement_rejects_quantity_above_remaining_line_quantity(self):
        with self.assertRaises(ReturnValidationError):
            _allocate_return_entitlement(
                net_total=Decimal("100.00"), sale_quantity=3,
                returned_quantity=2, prior_amount=Decimal("66.66"),
                quantity=2,
            )



class Phase11WorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.afn = Currency.objects.create(code="AFN", name="Afghani", is_base=True)
        cls.usd = Currency.objects.create(code="USD", name="US Dollar", is_base=False)
        seed_chart_of_accounts()

    def setUp(self):
        category = create_category(name="Phase 11 Category")
        unit = create_uom(name="Phase 11 Unit")
        self.product = create_product(
            code="P11-RETURN-1", name="Phase 11 Product",
            name_fa="محصول فاز یازده", category=category, primary_uom=unit,
        )
        self.unit = unit
        self.customer = create_party(name="Phase 11 Customer", is_customer=True)
        self.warehouse = create_warehouse(name="Phase 11 Warehouse")
        assign_warehouse_account(warehouse=self.warehouse, account="1410")
        self.day = date(2026, 1, 10)
        receive_stock(
            product=self.product, warehouse=self.warehouse, quantity=20,
            unit_cost="4", currency=self.afn, movement_date=self.day,
            reference="P11-STOCK-RECEIPT", description="Phase 11 test stock",
        )

    def make_sale(self, *, currency, payment_mode, document_number):
        sale = create_sale(
            customer=self.customer, sale_date=self.day, currency=currency,
            channel=SalesChannel.WHOLESALE, payment_mode=payment_mode,
            document_number=document_number,
            lines=[{
                "product": self.product, "unit": self.unit,
                "quantity": 10, "unit_price": "100",
                "allocations": [{"warehouse": self.warehouse, "quantity": 10}],
            }],
        )
        finalize_sale(sale=sale)
        line = sale.lines.get()
        check = prepare_warehouse_check(
            sale_line=line, warehouse=self.warehouse, quantity=10,
            number=f"WC-{document_number}",
        )
        finalize_warehouse_check(check=check)
        return sale, line

    def test_sale_unit_must_belong_to_product_and_stay_active_until_posting(self):
        def draft(unit):
            return create_sale(
                customer=self.customer, sale_date=self.day, currency=self.afn,
                channel=SalesChannel.WHOLESALE, payment_mode=PaymentMode.CASH,
                document_number="P11-UOM", lines=[{
                    "product": self.product, "unit": unit, "quantity": 1, "unit_price": "100",
                    "warehouse": self.warehouse,
                }],
            )
        with self.assertRaises(SalesValidationError):
            draft(create_uom(name="Unrelated"))
        sale = draft(self.unit)
        self.unit.is_active = False
        self.unit.save(update_fields=["is_active"])
        with self.assertRaises(SalesValidationError):
            finalize_sale(sale=sale)
        self.assertEqual(stock_for(self.product, self.warehouse), 20)

    def test_usd_return_refunded_in_afn_reduces_afn_cash_only(self):
        sale, line = self.make_sale(
            currency=self.usd, payment_mode=PaymentMode.CASH,
            document_number="P11-USD-CASH",
        )
        returned = create_sales_return(
            sale_line=line, warehouse=self.warehouse, quantity=2,
            return_date=self.day, reason="Customer returned two units",
            document_number="P11-SR-USD-AFN", idempotency_key="p11-sr-usd-afn",
        )
        refund = create_refund(
            sales_return=returned, refund_date=self.day,
            refund_currency=self.afn, entitlement_amount="200",
            rate="65", reason="Refund in AFN",
            document_number="P11-RF-USD-AFN", idempotency_key="p11-rf-usd-afn",
        )
        self.assertEqual(returned.entitlement_currency, self.usd)
        self.assertEqual(refund.refund_currency, self.afn)
        self.assertEqual(refund.refund_amount, Decimal("13000.00"))
        self.assertEqual(refund.journal_entry.currency, self.afn)
        cash_line = refund.journal_entry.lines.get(account__code="1110")
        self.assertEqual(cash_line.credit, Decimal("13000.00"))
        self.assertEqual(stock_for(self.product, self.warehouse), 12)

    def test_same_currency_refund_reduces_the_actual_cash_currency(self):
        _sale, line = self.make_sale(
            currency=self.afn, payment_mode=PaymentMode.CASH,
            document_number="P11-AFN-CASH",
        )
        returned = create_sales_return(
            sale_line=line, warehouse=self.warehouse, quantity=2,
            return_date=self.day, reason="AFN cash sale return",
            document_number="P11-SR-AFN", idempotency_key="p11-sr-afn",
        )
        refund = create_refund(
            sales_return=returned, refund_date=self.day,
            refund_currency=self.afn, entitlement_amount="200",
            reason="Refund in AFN", document_number="P11-RF-AFN",
            idempotency_key="p11-rf-afn",
        )
        self.assertFalse(hasattr(refund, "cross_currency_refund"))
        self.assertEqual(refund.journal_entry.currency, self.afn)
        self.assertEqual(
            refund.journal_entry.lines.get(account__code="1110").credit,
            Decimal("200.00"),
        )

    def test_afn_return_refunded_in_usd_uses_agreed_rate_for_cash_valuation(self):
        _sale, line = self.make_sale(
            currency=self.afn, payment_mode=PaymentMode.CASH,
            document_number="P11-AFN-USD",
        )
        returned = create_sales_return(
            sale_line=line, warehouse=self.warehouse, quantity=2,
            return_date=self.day, reason="AFN return refunded in USD",
            document_number="P11-SR-AFN-USD", idempotency_key="p11-sr-afn-usd",
        )
        refund = create_refund(
            sales_return=returned, refund_date=self.day,
            refund_currency=self.usd, entitlement_amount="200",
            rate="50", reason="Refund in USD",
            document_number="P11-RF-AFN-USD", idempotency_key="p11-rf-afn-usd",
        )
        self.assertEqual(refund.refund_amount, Decimal("4.00"))
        self.assertEqual(refund.journal_entry.currency, self.usd)
        self.assertEqual(refund.journal_entry.rate, Decimal("50.0000"))
        self.assertEqual(refund.journal_entry.afn_total, Decimal("200.00"))
        self.assertEqual(
            refund.journal_entry.lines.get(account__code="1110").credit,
            Decimal("4.00"),
        )

    def test_payment_after_return_respects_invoice_balance_and_reversal_order(self):
        sale, line = self.make_sale(currency=self.afn, payment_mode=PaymentMode.CREDIT,
                                    document_number="P11-NET")
        returned = create_sales_return(sale_line=line, warehouse=self.warehouse, quantity=2,
                                       return_date=self.day, reason="Partial return")
        self.assertEqual(invoice_outstanding(sale), Decimal("800.00"))
        payment = create_payment(party=self.customer, payment_date=self.day,
                                 currency=self.afn, amount=1000)
        allocation = allocate_payment(payment=payment, sale=sale, amount=1000,
                                      idempotency_key="p11-apply-after-return")
        self.assertEqual((allocation.amount, allocation.credit_amount), (800, 200))
        self.assertEqual(invoice_outstanding(sale), 0)
        with self.assertRaises(PaymentValidationError):
            reverse_payment(payment, reason="Still allocated")
        with self.assertRaises(JournalValidationError):
            reverse_journal(payment.journal_entry, "Still allocated", None)
        reverse_allocation(allocation, reason="Correction", idempotency_key="p11-undo")
        self.assertEqual(invoice_outstanding(sale), 800)
        reverse_payment(payment, reason="Released")
        reverse_sales_return(returned, reversal_date=self.day, reason="Correction")
        self.assertEqual(invoice_outstanding(sale), 1000)
        self.assertEqual(party_balance(self.customer, currency=self.afn, balance_type="RECEIVABLE")["balance"], 1000)

    def test_return_refund_and_reversal_cannot_predate_their_source(self):
        _, line = self.make_sale(currency=self.afn, payment_mode=PaymentMode.CASH,
                                 document_number="P11-DATES")
        args = dict(sale_line=line, warehouse=self.warehouse, quantity=2, reason="Dates")
        with self.assertRaises(ReturnValidationError):
            create_sales_return(**args, return_date=self.day - timedelta(days=1))
        returned = create_sales_return(**args, return_date=self.day + timedelta(days=1))
        with self.assertRaises(ReturnValidationError):
            create_refund(sales_return=returned, refund_date=self.day, refund_currency=self.afn,
                          entitlement_amount="200", reason="Too early")
        with self.assertRaises(ReturnValidationError):
            reverse_sales_return(returned, reversal_date=self.day, reason="Too early")
        returned.refresh_from_db()
        self.assertEqual(returned.status, SalesReturnStatus.POSTED)
        self.assertFalse(returned.refunds.exists())

    def test_unpaid_credit_sale_return_reduces_receivable_without_refund(self):
        _sale, line = self.make_sale(
            currency=self.afn, payment_mode=PaymentMode.CREDIT,
            document_number="P11-CREDIT",
        )
        returned = create_sales_return(
            sale_line=line, warehouse=self.warehouse, quantity=2,
            return_date=self.day, reason="Return against unpaid invoice",
            document_number="P11-SR-CREDIT", idempotency_key="p11-sr-credit",
        )
        lines = {
            row.account.code: row
            for row in returned.entitlement_journal.lines.all()
        }
        self.assertEqual(lines["1310"].credit, Decimal("200.00"))
        self.assertNotIn("2200", lines)
        self.assertEqual(returned.refundable_amount, Decimal("0.00"))
        self.assertEqual(returned.refunds.count(), 0)

    def test_return_reversal_is_blocked_when_returned_quantity_is_no_longer_in_stock(self):
        _sale, line = self.make_sale(
            currency=self.afn, payment_mode=PaymentMode.CASH,
            document_number="P11-STOCK-GUARD",
        )
        returned = create_sales_return(
            sale_line=line, warehouse=self.warehouse, quantity=2,
            return_date=self.day, reason="Return requiring stock guard",
            document_number="P11-SR-STOCK-GUARD",
            idempotency_key="p11-sr-stock-guard",
        )
        issue_stock(
            product=self.product, warehouse=self.warehouse, quantity=11,
            movement_date=self.day, reference="P11-LATER-ISSUE",
            description="Subsequent dispatch consumes returned stock",
        )
        with self.assertRaises(InventoryValidationError):
            reverse_sales_return(
                returned, reversal_date=self.day, reason="Cannot remove absent stock",
                document_number="P11-SRV-STOCK-GUARD",
                idempotency_key="p11-srv-stock-guard",
            )

    def test_refund_idempotency_key_rejects_changed_amount(self):
        _sale, line = self.make_sale(
            currency=self.afn, payment_mode=PaymentMode.CASH,
            document_number="P11-IDEM",
        )
        returned = create_sales_return(
            sale_line=line, warehouse=self.warehouse, quantity=2,
            return_date=self.day, reason="Idempotency test return",
            document_number="P11-SR-IDEM", idempotency_key="p11-sr-idem",
        )
        create_refund(
            sales_return=returned, refund_date=self.day,
            refund_currency=self.afn, entitlement_amount="100",
            reason="First partial refund", document_number="P11-RF-IDEM",
            idempotency_key="p11-refund-conflict",
        )
        with self.assertRaises(ReturnValidationError):
            create_refund(
                sales_return=returned, refund_date=self.day,
                refund_currency=self.afn, entitlement_amount="50",
                reason="Changed amount", idempotency_key="p11-refund-conflict",
            )

    def test_multiple_partial_refunds_cannot_exceed_return_entitlement(self):
        _sale, line = self.make_sale(
            currency=self.afn, payment_mode=PaymentMode.CASH,
            document_number="P11-PARTIAL-REFUNDS",
        )
        returned = create_sales_return(
            sale_line=line, warehouse=self.warehouse, quantity=2,
            return_date=self.day, reason="Partial refund limit",
            document_number="P11-SR-PARTIAL", idempotency_key="p11-sr-partial",
        )
        first = create_refund(
            sales_return=returned, refund_date=self.day,
            refund_currency=self.afn, entitlement_amount="75",
            document_number="P11-RF-PARTIAL-1", idempotency_key="p11-rf-partial-1",
        )
        second = create_refund(
            sales_return=returned, refund_date=self.day,
            refund_currency=self.afn, entitlement_amount="125",
            document_number="P11-RF-PARTIAL-2", idempotency_key="p11-rf-partial-2",
        )
        self.assertEqual(first.refund_amount + second.refund_amount, Decimal("200.00"))
        self.assertEqual(returned.refunds.filter(status="POSTED").count(), 2)
        with self.assertRaises(ReturnValidationError):
            create_refund(
                sales_return=returned, refund_date=self.day,
                refund_currency=self.afn, entitlement_amount="0.01",
                idempotency_key="p11-rf-partial-over",
            )

    def test_cross_currency_refund_requires_aggregate_reversal_and_return_can_then_reverse(self):
        _sale, line = self.make_sale(
            currency=self.usd, payment_mode=PaymentMode.CASH,
            document_number="P11-USD-REV",
        )
        returned = create_sales_return(
            sale_line=line, warehouse=self.warehouse, quantity=2,
            return_date=self.day, reason="Return before reversal",
            document_number="P11-SR-REV", idempotency_key="p11-sr-rev",
        )
        refund = create_refund(
            sales_return=returned, refund_date=self.day,
            refund_currency=self.afn, entitlement_amount="100",
            rate="65", reason="Partial AFN refund",
            document_number="P11-RF-REV", idempotency_key="p11-rf-rev",
        )
        cross = refund.cross_currency_refund
        with self.assertRaises(JournalValidationError):
            reverse_journal(cross.cash_journal, "Must use aggregate", None)
        with self.assertRaises(ReturnValidationError):
            reverse_sales_return(
                returned, reversal_date=self.day, reason="Cannot reverse with active refund",
                document_number="P11-SRV-ACTIVE-REFUND",
                idempotency_key="p11-srv-active-refund",
            )
        reversed_refund = reverse_refund(refund, reason="Refund correction")
        self.assertEqual(reversed_refund.status, RefundStatus.REVERSED)
        self.assertEqual(party_balance(self.customer, currency=self.usd, balance_type="CUSTOMER_CREDIT")["balance"], 200)
        reversal = reverse_sales_return(
            returned, reversal_date=self.day, reason="Return correction",
            document_number="P11-SRV-1", idempotency_key="p11-srv-1",
        )
        returned.refresh_from_db()
        self.assertEqual(returned.status, SalesReturnStatus.REVERSED)
        self.assertEqual(reversal.sales_return_id, returned.pk)
        self.assertEqual(party_balance(self.customer, currency=self.usd, balance_type="CUSTOMER_CREDIT")["balance"], 0)
        self.assertEqual(stock_for(self.product, self.warehouse), 10)


class Phase11RefundConcurrencyTests(AuditTriggerAwareTransactionTestCase):
    """PostgreSQL regression: concurrent refunds cannot exceed entitlement."""

    reset_sequences = True

    def setUp(self):
        self.afn = Currency.objects.create(code="AFN", name="Afghani", is_base=True)
        seed_chart_of_accounts()
        category = create_category(name="Phase 11 Concurrent Category")
        unit = create_uom(name="Phase 11 Concurrent Unit")
        product = create_product(
            code="P11-CONCURRENT", name="Phase 11 Concurrent Product",
            name_fa="محصول همزمان فاز یازده", category=category, primary_uom=unit,
        )
        customer = create_party(name="Phase 11 Concurrent Customer", is_customer=True)
        warehouse = create_warehouse(name="Phase 11 Concurrent Warehouse")
        assign_warehouse_account(warehouse=warehouse, account="1410")
        self.day = date(2026, 1, 10)
        receive_stock(
            product=product, warehouse=warehouse, quantity=20,
            unit_cost="4", currency=self.afn, movement_date=self.day,
            reference="P11-CONCURRENT-STOCK", description="Concurrency fixture",
        )
        sale = create_sale(
            customer=customer, sale_date=self.day, currency=self.afn,
            channel=SalesChannel.WHOLESALE, payment_mode=PaymentMode.CASH,
            document_number="P11-CONCURRENT-SALE",
            lines=[{"product": product, "unit": unit, "quantity": 10, "unit_price": "100",
                    "allocations": [{"warehouse": warehouse, "quantity": 10}]}],
        )
        finalize_sale(sale=sale)
        line = sale.lines.get()
        check = prepare_warehouse_check(
            sale_line=line, warehouse=warehouse, quantity=10,
            number="P11-CONCURRENT-CHECK",
        )
        finalize_warehouse_check(check=check)
        self.returned = create_sales_return(
            sale_line=line, warehouse=warehouse, quantity=2,
            return_date=self.day, reason="Concurrency return",
            document_number="P11-CONCURRENT-RETURN",
            idempotency_key="p11-concurrent-return",
        )

    def test_concurrent_refunds_cannot_over_refund_one_return(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row-level locking semantics")
        outcomes = []
        barrier = threading.Barrier(3)

        def worker(index):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                refund = create_refund(
                    sales_return=self.returned.pk,
                    refund_date=self.day,
                    refund_currency="AFN",
                    entitlement_amount="150",
                    reason=f"Concurrent refund {index}",
                    document_number=f"P11-CONCURRENT-REFUND-{index}",
                    idempotency_key=f"p11-concurrent-refund-{index}",
                )
                outcomes.append((index, "ok", refund.pk))
            except Exception as exc:  # noqa: BLE001 - capture worker outcome
                outcomes.append((index, "error", type(exc).__name__, str(exc)))
            finally:
                close_old_connections()

        workers = [threading.Thread(target=worker, args=(i,)) for i in (1, 2)]
        for worker_thread in workers:
            worker_thread.start()
        barrier.wait(timeout=5)
        for worker_thread in workers:
            worker_thread.join(timeout=15)
            self.assertFalse(worker_thread.is_alive(), "concurrent refund worker did not finish")

        successes = [item for item in outcomes if item[1] == "ok"]
        errors = [item for item in outcomes if item[1] == "error"]
        self.assertEqual(len(successes), 1, outcomes)
        self.assertEqual(len(errors), 1, outcomes)
        self.assertEqual(errors[0][2], "ReturnValidationError")
        refunds = self.returned.refunds.filter(status="POSTED")
        self.assertEqual(refunds.count(), 1)
        total = sum(refund.entitlement_amount for refund in refunds)
        self.assertEqual(total, Decimal("150.00"))
