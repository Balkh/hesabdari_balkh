from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from unittest.mock import patch

from accounting.coa import seed_chart_of_accounts
from accounting.models import JournalEntry, PostedImmutabilityError
from customer_custody.models import CustomerCustodyEvent, CustodyEventType
from customer_custody.services import custody_balance
from categories.services import create_category
from currencies.models import Currency
from inventory.models import StockMovement, WarehouseInventoryAccount
from inventory.stock import stock_for
from parties.services import create_party
from products.services import create_product
from uom.services import create_uom
from warehouses.services import create_warehouse

from purchases.models import PurchaseDeliveryMode
from purchases.services import create_purchase, post_purchase
from purchases.landed_cost_posting import _good_quantity_for_line, LandedCostPostingError
from sales.models import PaymentMode, SalesChannel, SaleStatus, TransitSaleAllocation
from sales.services import (
    SalesValidationError, create_sale, finalize_sale,
    finalize_warehouse_check, prepare_warehouse_check,
)
from sales.returns_services import create_sales_return, reverse_sales_return

from .models import GoodsInTransitLot, TransitCustomerCustody, TransitDestinationTransfer, TransitLotStatus, TransitReceipt, TransitLossEvent
from .services import TransitValidationError, receive_transit, transfer_transit_destination, record_transit_loss as record_transit_loss_service, complete_transit_purchase


class GoodsInTransitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed_chart_of_accounts()
        cls.afn = Currency.objects.create(code="AFN", name="Afghani", is_base=True)
        cls.usd = Currency.objects.create(code="USD", name="US Dollar")
        cls.user = get_user_model().objects.create_user("transit-user", password="x")

    def setUp(self):
        category = create_category(name="Transit Category", user=self.user)
        uom = create_uom(name="Transit Unit", user=self.user)
        self.product = create_product(
            code="TR-1", name="Transit Oil", name_fa="روغن در مسیر",
            category=category, primary_uom=uom, user=self.user,
        )
        self.supplier = create_party(name="Transit Supplier", is_supplier=True, user=self.user)
        self.customer = create_party(name="Transit Customer", is_customer=True, user=self.user)
        self.warehouse = create_warehouse(name="Transit Destination", user=self.user)
        WarehouseInventoryAccount.objects.create(
            warehouse=self.warehouse,
            account_id=self._account_id("1410"),
        )
        self.day = date(2026, 2, 1)

    def _account_id(self, code):
        from accounting.models import Account
        return Account.objects.get(code=code).pk

    def _purchase(self, **kwargs):
        params = dict(
            supplier=self.supplier,
            purchase_date=self.day,
            currency=self.usd,
            warehouse=self.warehouse,
            lines=[{"product": self.product, "quantity": 100, "unit_price": "100"}],
            rate="70",
            rate_date=self.day,
            delivery_mode=PurchaseDeliveryMode.IN_TRANSIT,
            user=self.user,
        )
        params.update(kwargs)
        return create_purchase(**params)

    def _record_loss_after_completion(self, *, lot, quantity, loss_date, reason, idempotency_key, user=None):
        complete_transit_purchase(
            purchase=lot.purchase, completion_date=lot.ownership_date,
            reason="All goods for this purchase invoice arrived; trip receipts consolidated.",
            idempotency_key=f"test-complete-{lot.purchase_id}", user=user or self.user,
        )
        return record_transit_loss_service(
            lot=lot, quantity=quantity, loss_date=loss_date, reason=reason,
            idempotency_key=idempotency_key, user=user or self.user,
        )

    def test_owned_purchase_creates_transit_not_warehouse_stock(self):
        purchase = self._purchase(document_number="PI-TRANSIT-001")
        post_purchase(purchase=purchase, user=self.user)

        line = purchase.lines.get()
        lot = GoodsInTransitLot.objects.get(purchase_line=line)

        self.assertEqual(lot.original_quantity, 100)
        self.assertEqual(lot.remaining_quantity, 100)
        self.assertEqual(lot.unit_cost, Decimal("100.0000"))
        self.assertEqual(lot.rate, Decimal("70.0000"))
        self.assertEqual(lot.status, TransitLotStatus.OPEN)
        self.assertEqual(stock_for(self.product, self.warehouse), 0)

        purchase_journal = JournalEntry.objects.get(
            source_type="PURCHASE", source_id=purchase.document_number
        )
        self.assertEqual(
            purchase_journal.lines.get(account__code="1430").debit,
            Decimal("10000.00"),
        )
        self.assertEqual(
            purchase_journal.lines.get(account__code="2110").credit,
            Decimal("10000.00"),
        )
        self.assertFalse(
            StockMovement.objects.filter(
                reference=f"{purchase.document_number}:LINE:{line.pk}"
            ).exists()
        )


    def test_transit_receipt_partitions_reconcile_same_source_value(self):
        """Approved allocation totals must reconcile irrespective of truck partitions."""
        for partition in ((1, 1, 1), (2, 1), (1, 2), (3,)):
            with self.subTest(partition=partition):
                suffix = "-".join(str(quantity) for quantity in partition)
                purchase = self._purchase(
                    document_number=f"PI-ROUND-{suffix}", currency=self.afn, rate="1",
                    discount="1.00",
                    lines=[{"product": self.product, "quantity": 3, "unit_price": "100.00"}],
                )
                post_purchase(purchase=purchase, user=self.user)
                lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
                self.assertEqual(purchase.total, Decimal("299.00"))
                self.assertEqual(lot.journal_entry.lines.get(account__code="1430").debit, purchase.total)
                records = []
                for index, quantity in enumerate(partition):
                    records.append(receive_transit(
                        lot=lot, quantity=quantity, receipt_date=date(2026, 2, 5 + index),
                        user=self.user, idempotency_key=f"round-{suffix}-{index}",
                    ))
                lot.refresh_from_db()
                self.assertEqual(lot.remaining_quantity, 0)
                self.assertEqual(lot.status, TransitLotStatus.CLOSED)
                self.assertEqual(sum(record.company_quantity for record in records), 3)
                credits = [record.journal_entry.lines.get(account__code="1430").credit for record in records]
                debits = [record.journal_entry.lines.get(account__code="1410").debit for record in records]
                self.assertEqual(credits, debits)
                self.assertEqual(sum(credits, Decimal("0.00")), purchase.total,
                                 f"Partition {partition}: source {purchase.total}, receipt credits {credits}")

    def test_transit_cost_reconciles_for_early_midway_and_late_freight(self):
        from purchases.landed_cost_services import create_landed_cost_draft, post_landed_cost
        from purchases.models import LandedCostAllocationMethod
        for timing in (0, 1, 2, 3, "mixed"):
            with self.subTest(post_after=timing):
                purchase = self._purchase(
                    document_number=f"PI-COST-{timing}", currency=self.afn, rate="1",
                    lines=[{"product": self.product, "quantity": 3, "unit_price": "100"}],
                )
                post_purchase(purchase=purchase, user=self.user)
                line = purchase.lines.get()
                lot = GoodsInTransitLot.objects.get(purchase_line=line)
                for step in range(4):
                    if step == timing or (timing == "mixed" and step == 0):
                        cost = create_landed_cost_draft(
                            document_number=f"LC-SPLIT-{timing}", payee=self.supplier,
                            cost_date=self.day, currency=self.afn, amount="1.00",
                            exchange_rate="1", rate_date=self.day, category="FREIGHT",
                            purchase_line_ids=[line.pk], allocation_method=LandedCostAllocationMethod.DIRECT,
                            user=self.user, idempotency_key=f"split-cost-{timing}",
                        )
                        posted = post_landed_cost(cost_document=cost, user=self.user)
                    if timing == "mixed" and step == 1:
                        sale = create_sale(
                            customer=self.customer, sale_date=self.day, currency=self.afn,
                            channel=SalesChannel.WHOLESALE, payment_mode=PaymentMode.CREDIT,
                            lines=[{"product": self.product, "unit": self.product.primary_uom,
                                    "quantity": 1, "unit_price": "120", "transit_lot": lot}],
                            user=self.user, document_number="SI-COST-MIXED",
                        )
                        finalize_sale(sale=sale, user=self.user)
                    elif step < 3:
                        receive_transit(lot=lot, quantity=1, receipt_date=self.day,
                                        user=self.user, idempotency_key=f"trip-{timing}-{step}")
                credits = [a.journal_entry.lines.get(account__code="1430").credit
                           for a in posted.valuation_adjustments.order_by("pk")]
                self.assertEqual(credits, [Decimal("0.33"), Decimal("0.34"), Decimal("0.33")])
                self.assertEqual(sum(credits), posted.journal_entry.lines.get(account__code="1430").debit)

    def test_zero_value_transit_line_cannot_leave_an_unreceivable_lot(self):
        from purchases.services import PurchaseValidationError
        purchase = self._purchase(
            document_number="PI-ZERO", currency=self.afn, rate="1",
            lines=[{"product": self.product, "quantity": 1, "unit_price": "0"},
                   {"product": self.product, "quantity": 1, "unit_price": "100"}],
        )
        with self.assertRaises(PurchaseValidationError):
            post_purchase(purchase=purchase, user=self.user)
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, "DRAFT")
        self.assertFalse(purchase.transit_lots.exists())
        self.assertFalse(JournalEntry.objects.exists())

    def test_partial_receipt_cannot_leave_unreceivable_zero_value_remainder(self):
        purchase = self._purchase(
            document_number="PI-TINY", currency=self.afn, rate="1",
            lines=[{"product": self.product, "quantity": 3, "unit_price": "0.0040"}],
        )
        post_purchase(purchase=purchase, user=self.user)
        lot = purchase.transit_lots.get()
        self.assertEqual(purchase.total, Decimal("0.01"))
        for qty in (1, 2):
            with self.subTest(quantity=qty), self.assertRaises(TransitValidationError):
                receive_transit(lot=lot, receipt_date=self.day, quantity=qty,
                                user=self.user, idempotency_key="tiny-trip")
        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 3)
        self.assertFalse(lot.receipts.exists())
        receipt = receive_transit(lot=lot, receipt_date=self.day, quantity=3,
                                  user=self.user, idempotency_key="tiny-trip")
        self.assertEqual(receipt.journal_entry.lines.get(account__code="1430").credit, Decimal("0.01"))
        self.assertEqual(stock_for(self.product, self.warehouse), 3)

    def test_transit_base_value_shared_by_receipts_and_supplier_return(self):
        from purchases.services import post_transit_purchase_return, reverse_purchase_return
        purchase = self._purchase(
            document_number="PI-ROUND-MIX", currency=self.afn, rate="1",
            discount="1.00",
            lines=[{"product": self.product, "quantity": 3, "unit_price": "100.00"}],
        )
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        first = receive_transit(lot=lot, quantity=1, receipt_date=date(2026, 2, 5),
                                user=self.user, idempotency_key="round-mix-first")
        returned = post_transit_purchase_return(
            purchase=purchase, transit_lot=lot, quantity=1, return_date=date(2026, 2, 6),
            reason="Supplier return", user=self.user, idempotency_key="round-mix-return",
        )
        self.assertEqual(first.journal_entry.lines.get(account__code="1430").credit, Decimal("99.67"))
        self.assertEqual(returned.amount, Decimal("99.66"))
        reverse_purchase_return(returned, reason="Return reversed", user=self.user,
                                idempotency_key="round-mix-reverse")
        last = receive_transit(lot=lot, quantity=2, receipt_date=date(2026, 2, 7),
                               user=self.user, idempotency_key="round-mix-last")
        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 0)
        self.assertEqual(last.journal_entry.lines.get(account__code="1430").credit, Decimal("199.33"))
        self.assertEqual(stock_for(self.product, self.warehouse), 3)

    def test_partial_receipt_moves_only_received_quantity_to_warehouse(self):
        purchase = self._purchase(document_number="PI-TRANSIT-002")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())

        receipt = receive_transit(
            lot=lot, quantity=60, receipt_date=date(2026, 2, 5),
            user=self.user, idempotency_key="transit-receipt-002",
        )

        lot.refresh_from_db()
        self.assertEqual(receipt.quantity, 60)
        self.assertEqual(lot.remaining_quantity, 40)
        self.assertEqual(lot.status, TransitLotStatus.OPEN)
        self.assertEqual(stock_for(self.product, self.warehouse), 60)

        movement = receipt.stock_movement
        self.assertEqual(movement.quantity, 60)
        self.assertEqual(movement.unit_cost, Decimal("100.0000"))
        self.assertEqual(movement.unit_cost_afn, Decimal("7000.0000"))

        journal = receipt.journal_entry
        self.assertEqual(journal.lines.get(account__code="1410").debit, Decimal("6000.00"))
        self.assertEqual(journal.lines.get(account__code="1430").credit, Decimal("6000.00"))

    def test_multiple_receipts_close_exactly_at_zero(self):
        purchase = self._purchase(document_number="PI-TRANSIT-003")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())

        receive_transit(
            lot=lot, quantity=30, receipt_date=date(2026, 2, 5),
            user=self.user, idempotency_key="transit-receipt-003-a",
        )
        receive_transit(
            lot=lot, quantity=20, receipt_date=date(2026, 2, 6),
            user=self.user, idempotency_key="transit-receipt-003-b",
        )
        receive_transit(
            lot=lot, quantity=50, receipt_date=date(2026, 2, 7),
            user=self.user, idempotency_key="transit-receipt-003-c",
        )

        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 0)
        self.assertEqual(lot.status, TransitLotStatus.CLOSED)
        self.assertEqual(stock_for(self.product, self.warehouse), 100)

    def test_receipt_cannot_exceed_remaining_transit(self):
        purchase = self._purchase(document_number="PI-TRANSIT-004")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())

        with self.assertRaises(TransitValidationError):
            receive_transit(
                lot=lot, quantity=101, receipt_date=date(2026, 2, 5),
                user=self.user, idempotency_key="transit-receipt-004",
            )

        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 100)
        self.assertEqual(stock_for(self.product, self.warehouse), 0)

    def test_receipt_idempotency_has_one_business_effect(self):
        purchase = self._purchase(document_number="PI-TRANSIT-005")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())

        first = receive_transit(
            lot=lot, quantity=25, receipt_date=date(2026, 2, 5),
            user=self.user, idempotency_key="transit-receipt-005",
        )
        second = receive_transit(
            lot=lot, quantity=25, receipt_date=date(2026, 2, 5),
            user=self.user, idempotency_key="transit-receipt-005",
        )

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(TransitReceipt.objects.filter(lot=lot).count(), 1)
        self.assertEqual(stock_for(self.product, self.warehouse), 25)

    def test_receipt_retry_conflict_and_pre_ownership_date_are_rejected(self):
        purchase = self._purchase(document_number="PI-RETRY")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        args = dict(lot=lot, quantity=2, receipt_date=self.day, user=self.user, idempotency_key="trip")
        receive_transit(**args)
        for change in ({"quantity": 3}, {"receipt_date": date(2026, 2, 2)},
                       {"receipt_date": date(2026, 1, 31), "idempotency_key": "prior"}):
            with self.subTest(change=change), self.assertRaises(TransitValidationError):
                receive_transit(**{**args, **change})
        self.assertEqual(lot.receipts.count(), 1)
        self.assertEqual(stock_for(self.product, self.warehouse), 2)

    def test_sale_from_transit_consumes_owned_transit_and_posts_cogs(self):
        purchase = self._purchase(document_number="PI-TRANSIT-SALE-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())

        sale = create_sale(
            customer=self.customer,
            sale_date=date(2026, 2, 10),
            currency=self.usd,
            channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT,
            lines=[{
                "product": self.product,
                "unit": self.product.primary_uom,
                "quantity": 20,
                "unit_price": "120",
                "transit_lot": lot,
            }],
            user=self.user,
            document_number="SI-TRANSIT-001",
        )
        sale = finalize_sale(sale=sale, user=self.user)

        lot.refresh_from_db()
        line = sale.lines.get()
        allocation = TransitSaleAllocation.objects.get(sale_line=line)

        self.assertEqual(sale.status, SaleStatus.FINALIZED)
        self.assertEqual(lot.remaining_quantity, 80)
        self.assertEqual(allocation.quantity, 20)
        self.assertEqual(allocation.unit_cost, Decimal("100.0000"))
        self.assertEqual(
            allocation.cogs_journal.lines.get(account__code="5100").debit,
            Decimal("2000.00"),
        )
        self.assertEqual(
            allocation.cogs_journal.lines.get(account__code="1430").credit,
            Decimal("2000.00"),
        )
        self.assertEqual(stock_for(self.product, self.warehouse), 0)

    def test_fully_sold_transit_lot_stays_open_until_customer_goods_arrive(self):
        purchase = self._purchase(document_number="PI-TR-FULL-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        sale = create_sale(
            customer=self.customer, sale_date=date(2026, 2, 10),
            currency=self.usd, channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT,
            lines=[{
                "product": self.product, "unit": self.product.primary_uom,
                "quantity": 100, "unit_price": "120", "transit_lot": lot,
            }],
            user=self.user, document_number="SI-TR-FULL-001",
        )

        finalize_sale(sale=sale, user=self.user)
        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 0)
        self.assertEqual(lot.status, TransitLotStatus.OPEN)

        receipt = receive_transit(
            lot=lot, quantity=100, receipt_date=date(2026, 2, 12),
            user=self.user, idempotency_key="transit-full-sale-receipt-001",
        )
        lot.refresh_from_db()
        entitlement = sale.lines.get().customer_ownership_entitlement
        self.assertEqual(receipt.company_quantity, 0)
        self.assertEqual(receipt.customer_custody_quantity, 100)
        self.assertIsNone(receipt.stock_movement_id)
        self.assertIsNone(receipt.journal_entry_id)
        self.assertEqual(lot.status, TransitLotStatus.CLOSED)
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 100)
        self.assertEqual(stock_for(self.product, self.warehouse), 0)
        self.assertEqual(
            JournalEntry.objects.filter(source_type="SALES_COGS_TRANSIT").count(), 1
        )
        self.assertEqual(
            JournalEntry.objects.filter(source_type="SALES_COGS").count(), 0
        )

    def test_fully_sold_transit_lot_supports_partial_receipts_until_closed(self):
        purchase = self._purchase(document_number="PI-TR-FULL-PART-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        sale = create_sale(
            customer=self.customer, sale_date=date(2026, 2, 10),
            currency=self.usd, channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT,
            lines=[{
                "product": self.product, "unit": self.product.primary_uom,
                "quantity": 100, "unit_price": "120", "transit_lot": lot,
            }],
            user=self.user, document_number="SI-TR-FULL-PART-001",
        )
        finalize_sale(sale=sale, user=self.user)

        first = receive_transit(
            lot=lot, quantity=60, receipt_date=date(2026, 2, 12),
            user=self.user, idempotency_key="transit-full-part-receipt-001a",
        )
        lot.refresh_from_db()
        self.assertEqual(first.company_quantity, 0)
        self.assertEqual(first.customer_custody_quantity, 60)
        self.assertEqual(lot.remaining_quantity, 0)
        self.assertEqual(lot.status, TransitLotStatus.OPEN)
        entitlement = sale.lines.get().customer_ownership_entitlement
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 60)
        self.assertEqual(stock_for(self.product, self.warehouse), 0)

        second = receive_transit(
            lot=lot, quantity=40, receipt_date=date(2026, 2, 13),
            user=self.user, idempotency_key="transit-full-part-receipt-001b",
        )
        lot.refresh_from_db()
        self.assertEqual(second.company_quantity, 0)
        self.assertEqual(second.customer_custody_quantity, 40)
        self.assertEqual(lot.status, TransitLotStatus.CLOSED)
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 100)
        self.assertEqual(stock_for(self.product, self.warehouse), 0)
        self.assertEqual(
            JournalEntry.objects.filter(source_type="SALES_COGS_TRANSIT").count(), 1
        )
        self.assertEqual(
            JournalEntry.objects.filter(source_type="SALES_COGS").count(), 0
        )

    def test_sale_cannot_consume_more_transit_than_available(self):
        purchase = self._purchase(document_number="PI-TRANSIT-SALE-002")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())

        sale = create_sale(
            customer=self.customer,
            sale_date=date(2026, 2, 10),
            currency=self.usd,
            channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT,
            lines=[{
                "product": self.product,
                "unit": self.product.primary_uom,
                "quantity": 101,
                "unit_price": "120",
                "transit_lot": lot,
            }],
            user=self.user,
            document_number="SI-TRANSIT-002",
        )
        with self.assertRaises(SalesValidationError):
            finalize_sale(sale=sale, user=self.user)

        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 100)
        self.assertEqual(sale.status, SaleStatus.DRAFT)


    def test_sale_then_full_physical_receipt_creates_customer_custody_without_company_stock(self):
        purchase = self._purchase(document_number="PI-TRANSIT-CUSTODY-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        sale = create_sale(customer=self.customer, sale_date=date(2026, 2, 10), currency=self.usd, channel=SalesChannel.WHOLESALE, payment_mode=PaymentMode.CREDIT, lines=[{"product": self.product, "unit": self.product.primary_uom, "quantity": 20, "unit_price": "120", "transit_lot": lot}], user=self.user, document_number="SI-TRANSIT-CUSTODY-001")
        finalize_sale(sale=sale, user=self.user)
        receipt = receive_transit(lot=lot, quantity=100, receipt_date=date(2026, 2, 12), user=self.user, idempotency_key="transit-custody-001")
        lot.refresh_from_db()
        self.assertEqual(receipt.company_quantity, 80)
        self.assertEqual(receipt.customer_custody_quantity, 20)
        self.assertEqual(lot.remaining_quantity, 0)
        self.assertEqual(stock_for(self.product, self.warehouse), 80)
        entitlement = sale.lines.get().customer_ownership_entitlement
        custody = CustomerCustodyEvent.objects.get(
            entitlement=entitlement, event_type=CustodyEventType.PLACED
        )
        self.assertEqual(custody.quantity, 20)
        self.assertEqual(custody.customer_id, self.customer.pk)
        self.assertEqual(custody.warehouse_id, self.warehouse.pk)
        self.assertEqual(TransitCustomerCustody.objects.filter(receipt=receipt).count(), 0)

        check = prepare_warehouse_check(
            sale_line=sale.lines.get(), warehouse=self.warehouse,
            quantity=20, number="WC-TRANSIT-CUSTODY-001",
        )
        finalized_check = finalize_warehouse_check(check=check, user=self.user)
        self.assertEqual(finalized_check.status, "FINALIZED")
        self.assertIsNone(finalized_check.stock_movement_id)
        self.assertIsNone(finalized_check.cogs_journal_id)
        self.assertEqual(stock_for(self.product, self.warehouse), 80)
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 0)
        self.assertEqual(
            JournalEntry.objects.filter(source_type="SALES_COGS_TRANSIT").count(), 1
        )
        self.assertEqual(
            JournalEntry.objects.filter(source_type="SALES_COGS").count(), 0
        )


    def test_partial_receipts_keep_transit_open_until_sold_customer_goods_arrive(self):
        purchase = self._purchase(document_number="PI-TR-CUST-PART-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        sale = create_sale(
            customer=self.customer, sale_date=date(2026, 2, 10),
            currency=self.usd, channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT,
            lines=[{
                "product": self.product, "unit": self.product.primary_uom,
                "quantity": 20, "unit_price": "120", "transit_lot": lot,
            }],
            user=self.user, document_number="SI-TR-CUST-PART-001",
        )
        finalize_sale(sale=sale, user=self.user)

        first = receive_transit(
            lot=lot, quantity=90, receipt_date=date(2026, 2, 12),
            user=self.user, idempotency_key="transit-custody-partial-001a",
        )
        lot.refresh_from_db()
        self.assertEqual(first.company_quantity, 80)
        self.assertEqual(first.customer_custody_quantity, 10)
        self.assertEqual(lot.remaining_quantity, 0)
        self.assertEqual(lot.status, TransitLotStatus.OPEN)

        second = receive_transit(
            lot=lot, quantity=10, receipt_date=date(2026, 2, 13),
            user=self.user, idempotency_key="transit-custody-partial-001b",
        )
        lot.refresh_from_db()
        self.assertEqual(second.company_quantity, 0)
        self.assertEqual(second.customer_custody_quantity, 10)
        self.assertIsNone(second.stock_movement_id)
        self.assertIsNone(second.journal_entry_id)
        self.assertEqual(lot.status, TransitLotStatus.CLOSED)
        entitlement = sale.lines.get().customer_ownership_entitlement
        self.assertEqual(
            CustomerCustodyEvent.objects.filter(
                entitlement=entitlement, event_type=CustodyEventType.PLACED
            ).count(), 2
        )
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 20)
        self.assertEqual(stock_for(self.product, self.warehouse), 80)


    def test_released_transit_custody_does_not_allow_duplicate_physical_receipt(self):
        purchase = self._purchase(document_number="PI-TR-RELEASE-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        sale = create_sale(
            customer=self.customer, sale_date=date(2026, 2, 10),
            currency=self.usd, channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT,
            lines=[{
                "product": self.product, "unit": self.product.primary_uom,
                "quantity": 20, "unit_price": "120", "transit_lot": lot,
            }],
            user=self.user, document_number="SI-TR-RELEASE-001",
        )
        finalize_sale(sale=sale, user=self.user)

        first = receive_transit(
            lot=lot, quantity=90, receipt_date=date(2026, 2, 12),
            user=self.user, idempotency_key="transit-release-receipt-001a",
        )
        self.assertEqual(first.company_quantity, 80)
        self.assertEqual(first.customer_custody_quantity, 10)
        entitlement = sale.lines.get().customer_ownership_entitlement

        check = prepare_warehouse_check(
            sale_line=sale.lines.get(), warehouse=self.warehouse,
            quantity=10, number="WC-TR-RELEASE-001",
        )
        finalize_warehouse_check(check=check, user=self.user)
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 0)

        # Released custody remains physically received; it must not be counted
        # as unreceived Transit quantity again.
        with self.assertRaises(TransitValidationError):
            receive_transit(
                lot=lot, quantity=20, receipt_date=date(2026, 2, 13),
                user=self.user, idempotency_key="transit-release-overreceipt-001",
            )

        second = receive_transit(
            lot=lot, quantity=10, receipt_date=date(2026, 2, 13),
            user=self.user, idempotency_key="transit-release-receipt-001b",
        )
        lot.refresh_from_db()
        self.assertEqual(second.company_quantity, 0)
        self.assertEqual(second.customer_custody_quantity, 10)
        self.assertEqual(lot.remaining_quantity, 0)
        self.assertEqual(lot.status, TransitLotStatus.CLOSED)
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 10)
        self.assertEqual(stock_for(self.product, self.warehouse), 80)

    def test_legacy_custody_bridge_is_not_double_counted_as_transit_receipt(self):
        purchase = self._purchase(document_number="PI-TR-LEGACY-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        sale = create_sale(
            customer=self.customer, sale_date=date(2026, 2, 10),
            currency=self.usd, channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT,
            lines=[{
                "product": self.product, "unit": self.product.primary_uom,
                "quantity": 20, "unit_price": "120", "transit_lot": lot,
            }],
            user=self.user, document_number="SI-TR-LEGACY-001",
        )
        finalize_sale(sale=sale, user=self.user)

        # Simulate an older partial receipt recorded in the legacy custody table.
        receipt = TransitReceipt.objects.create(
            lot=lot, warehouse=self.warehouse, quantity=90,
            company_quantity=80, customer_custody_quantity=10,
            receipt_date=date(2026, 2, 12),
            idempotency_key="legacy-transit-receipt-001", created_by=self.user,
        )
        TransitCustomerCustody.objects.create(
            receipt=receipt, sale_line=sale.lines.get(), customer=self.customer,
            warehouse=self.warehouse, quantity=10, receipt_date=date(2026, 2, 12),
        )
        lot.remaining_quantity = 0
        lot.status = TransitLotStatus.OPEN
        lot.save(allow_state_transition=True, update_fields={"remaining_quantity", "status"})

        check = prepare_warehouse_check(
            sale_line=sale.lines.get(), warehouse=self.warehouse,
            quantity=5, number="WC-TR-LEGACY-001",
        )
        finalize_warehouse_check(check=check, user=self.user)
        entitlement = sale.lines.get().customer_ownership_entitlement
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 5)

        # Ten of the twenty sold units have physically arrived. Releasing five
        # must not make the ten already received count twice or hide the other ten.
        second = receive_transit(
            lot=lot, quantity=10, receipt_date=date(2026, 2, 13),
            user=self.user, idempotency_key="legacy-transit-receipt-002",
        )
        lot.refresh_from_db()
        self.assertEqual(second.company_quantity, 0)
        self.assertEqual(second.customer_custody_quantity, 10)
        self.assertEqual(lot.status, TransitLotStatus.CLOSED)
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 15)

    def _legacy_mixed_trip(self, *, linked_units=2):
        line = self._priced_transit_sale(units=10, sold=4)
        lot = line.transit_lot
        receipt = TransitReceipt.objects.create(
            lot=lot, warehouse=self.warehouse, quantity=8, company_quantity=6,
            customer_custody_quantity=2, receipt_date=self.day,
            idempotency_key=f"old-mixed-{lot.pk}", created_by=self.user,
        )
        if linked_units:
            TransitCustomerCustody.objects.create(
                receipt=receipt, sale_line=line, customer=self.customer, warehouse=self.warehouse,
                quantity=linked_units, receipt_date=self.day,
            )
        lot.remaining_quantity = 0
        lot.save(allow_state_transition=True, update_fields={"remaining_quantity", "status"})
        return lot, line

    def test_legacy_arrival_does_not_create_or_certify_company_stock(self):
        lot, _ = self._legacy_mixed_trip()
        before = JournalEntry.objects.count()
        request = dict(lot=lot, quantity=2, receipt_date=self.day, user=self.user, idempotency_key="custody-last")
        arrival = receive_transit(**request)
        self.assertEqual(receive_transit(**request).pk, arrival.pk)
        self.assertEqual(arrival.customer_custody_quantity, 2)
        self.assertIsNone(arrival.stock_movement_id)
        self.assertIsNone(arrival.journal_entry_id)
        self.assertFalse(StockMovement.objects.exists())
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertEqual(lot.receipts.count(), 2)
        # A physical custody receipt must not stand in for missing financial evidence.
        with self.assertRaisesRegex(TransitValidationError, "ownership evidence"):
            complete_transit_purchase(purchase=lot.purchase, completion_date=self.day, reason="Trips received",
                                      idempotency_key="complete-old", user=self.user)

    def test_legacy_arrival_requires_the_full_custody_quantity(self):
        for linked_units in (0, 1):
            with self.subTest(linked_units=linked_units):
                lot, _ = self._legacy_mixed_trip(linked_units=linked_units)
                with self.assertRaisesRegex(TransitValidationError, "ownership evidence"):
                    receive_transit(lot=lot, quantity=2, receipt_date=self.day, user=self.user,
                                    idempotency_key=f"bad-custody-{lot.pk}")
                self.assertEqual(lot.receipts.count(), 1)

    def test_legacy_arrival_still_rejects_reversed_sale_costs(self):
        from accounting.services import reverse_journal

        lot, line = self._legacy_mixed_trip()
        reverse_journal(line.transit_allocation.cogs_journal, "Incorrect sale", self.user)
        with self.assertRaisesRegex(TransitValidationError, "journal evidence"):
            receive_transit(lot=lot, quantity=2, receipt_date=self.day, user=self.user,
                            idempotency_key="reversed-custody")
        self.assertEqual(lot.receipts.count(), 1)
        self.assertFalse(CustomerCustodyEvent.objects.exists())

    def test_transit_destination_transfer_rejects_partial_quantity_for_single_destination_lot(self):
        purchase = self._purchase(document_number="PI-TRANSIT-MOVE-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        second = create_warehouse(name="Transit Destination 2", user=self.user)
        WarehouseInventoryAccount.objects.create(warehouse=second, account_id=self._account_id("1420"))

        with self.assertRaisesRegex(TransitValidationError, "full remaining Transit quantity"):
            transfer_transit_destination(
                lot=lot, warehouse=second, quantity=40,
                transfer_date=date(2026, 2, 3), user=self.user,
                idempotency_key="transit-move-partial-001",
            )
        lot.refresh_from_db()
        self.assertEqual(lot.destination_warehouse_id, self.warehouse.pk)
        self.assertEqual(lot.remaining_quantity, 100)
        self.assertEqual(TransitDestinationTransfer.objects.filter(lot=lot).count(), 0)

        row = transfer_transit_destination(
            lot=lot, warehouse=second, quantity=100,
            transfer_date=date(2026, 2, 3), user=self.user,
            idempotency_key="transit-move-full-001",
        )
        lot.refresh_from_db()
        self.assertEqual(row.quantity, 100)
        self.assertEqual(row.from_warehouse_id, self.warehouse.pk)
        self.assertEqual(row.to_warehouse_id, second.pk)
        self.assertEqual(lot.destination_warehouse_id, second.pk)
        self.assertEqual(lot.remaining_quantity, 100)

    def _priced_transit_sale(self, *, units=3, sold=3, before=0, currency=None, rate="1"):
        purchase = self._purchase(
            currency=currency or self.afn, rate=rate, discount="1.00",
            lines=[{"product": self.product, "quantity": units, "unit_price": "100.00"}],
        )
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase=purchase)
        if before:
            receive_transit(lot=lot, quantity=before, receipt_date=self.day, user=self.user,
                            idempotency_key=f"initial-{lot.pk}")
        sale = create_sale(
            customer=self.customer, sale_date=self.day, currency=self.afn,
            channel=SalesChannel.WHOLESALE, payment_mode=PaymentMode.CREDIT,
            lines=[{"product": self.product, "unit": self.product.primary_uom,
                    "quantity": sold, "unit_price": "8000", "transit_lot": lot}],
            user=self.user,
        )
        finalize_sale(sale=sale, user=self.user)
        return sale.lines.get()

    def _release_transit(self, line, units):
        receipt = receive_transit(lot=line.transit_lot, quantity=units, receipt_date=self.day,
                                  user=self.user, idempotency_key=f"receive-{line.pk}")
        check = prepare_warehouse_check(sale_line=line, warehouse=self.warehouse,
                                        quantity=line.quantity, number=f"WC-RELEASE-{line.pk}")
        finalize_warehouse_check(check=check, user=self.user)
        return receipt

    def _customer_return(self, line, index, quantity=1):
        return create_sales_return(
            sale_line=line, warehouse=self.warehouse, quantity=quantity,
            return_date=self.day, reason="Returned after handover", user=self.user,
            idempotency_key=f"customer-return-{line.pk}-{index}",
        )

    def test_split_transit_sales_returns_restore_only_the_posted_cost(self):
        from security.audit_chain import verify_audit_chain

        line = self._priced_transit_sale()
        self._release_transit(line, 3)
        source = line.transit_allocation.cogs_journal
        self.assertEqual(source.afn_total, Decimal("299.00"))
        returns = [self._customer_return(line, i) for i in range(3)]
        credits = [r.cogs_journal.lines.get(account__code="5100").credit for r in returns]
        self.assertEqual(sum(credits), source.afn_total)
        self.assertEqual(credits, [Decimal("99.67"), Decimal("99.66"), Decimal("99.67")])
        self.assertEqual(self._customer_return(line, 1).pk, returns[1].pk)
        reverse_sales_return(returns[1], reversal_date=self.day, reason="Incorrect return",
                             idempotency_key="undo-middle", user=self.user)
        replacement = self._customer_return(line, 3)
        self.assertEqual(replacement.cogs_journal.lines.get(account__code="1410").debit, credits[1])
        self.assertEqual(stock_for(self.product, self.warehouse), 3)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_transit_sales_return_uses_afn_equivalent_of_actual_sale_share(self):
        line = self._priced_transit_sale(sold=1, before=1, currency=self.usd, rate="70")
        self._release_transit(line, 2)
        source = line.transit_allocation.cogs_journal
        self.assertEqual(source.total_debit, Decimal("99.66"))
        self.assertEqual(source.afn_total, Decimal("6976.20"))
        returned = self._customer_return(line, 0)
        self.assertEqual(returned.cogs_journal.currency, self.afn)
        self.assertEqual(returned.cogs_journal.total_credit, source.afn_total)
        self.assertEqual(returned.return_movement.unit_cost, line.transit_allocation.unit_cost)

    def test_supplier_return_keeps_sold_units_receivable_until_custody_arrives(self):
        from purchases.services import post_transit_purchase_return, reverse_purchase_return

        line = self._priced_transit_sale(sold=1)
        lot = line.transit_lot
        args = dict(purchase=lot.purchase, transit_lot=lot, quantity=2, return_date=self.day,
                    reason="Defective shipment", user=self.user, idempotency_key="send-back")
        result = post_transit_purchase_return(**args)
        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 0)
        self.assertEqual(lot.status, TransitLotStatus.OPEN)
        self.assertEqual(post_transit_purchase_return(**args).pk, result.pk)
        receipt = self._release_transit(line, 1)
        self.assertEqual(receipt.customer_custody_quantity, 1)
        self.assertIsNone(receipt.stock_movement_id)
        self.assertIsNone(receipt.journal_entry_id)
        lot.refresh_from_db()
        self.assertEqual(lot.status, TransitLotStatus.CLOSED)
        reverse_purchase_return(result, reason="Correction", user=self.user,
                                idempotency_key="restore-returned")
        post_transit_purchase_return(**dict(args, idempotency_key="corrected-return"))
        lot.refresh_from_db()
        self.assertEqual(lot.status, TransitLotStatus.CLOSED)
        self.assertEqual(stock_for(self.product, self.warehouse), 0)

    def test_transit_supplier_return_exact_retry_does_not_post_twice(self):
        from purchases.services import PurchaseValidationError, post_transit_purchase_return

        line = self._priced_transit_sale(sold=1)
        lot = line.transit_lot
        args = dict(purchase=lot.purchase, transit_lot=lot, quantity=1, return_date=self.day,
                    reason="Rejected unit", user=self.user, idempotency_key="retry-supplier")
        first = post_transit_purchase_return(**args)
        self.assertEqual(post_transit_purchase_return(**args).pk, first.pk)
        other = get_user_model().objects.create_user("other-returner")
        for change in ({"quantity": 2}, {"user": other}, {"reason": "Different"}):
            with self.subTest(change=change), self.assertRaises(PurchaseValidationError):
                post_transit_purchase_return(**dict(args, **change))
        self.assertEqual(lot.purchase_returns.count(), 1)
        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 1)

    def _transit_freight(self, line, amount="1.00"):
        from purchases.landed_cost_services import create_landed_cost_draft, post_landed_cost
        from purchases.models import LandedCostAllocationMethod

        draft = create_landed_cost_draft(
            document_number=f"LC-RETURN-{line.pk}", payee=self.supplier, cost_date=self.day,
            currency=self.afn, amount=amount, exchange_rate="1", rate_date=self.day,
            category="FREIGHT", purchase_line_ids=[line.transit_lot.purchase_line_id],
            allocation_method=LandedCostAllocationMethod.DIRECT,
            user=self.user, idempotency_key=f"freight-return-{line.pk}",
        )
        return post_landed_cost(cost_document=draft, user=self.user)

    def test_returned_freight_matches_the_sold_share_for_early_and_late_costs(self):
        from accounting.balances import account_balance
        from accounting.models import Account

        for timing in range(4):
            with self.subTest(freight_after_returns=timing):
                line = self._priced_transit_sale()
                self._release_transit(line, 3)
                for i in range(4):
                    if i == timing:
                        cost = self._transit_freight(line)
                    if i < 3:
                        self._customer_return(line, i)
                adjustments = cost.valuation_adjustments
                sale = adjustments.get(adjustment_type="TRANSIT_SALE")
                credits = list(adjustments.filter(adjustment_type="SALES_RETURN").order_by(
                    "movement_id").values_list("amount_afn", flat=True))
                self.assertEqual(sum(credits), sale.amount_afn)
                self.assertEqual(credits, [Decimal("0.33"), Decimal("0.34"), Decimal("0.33")])
                self.assertEqual(account_balance(Account.objects.get(code="5100"))["balance"], 0)

    def test_reversing_transit_return_restores_its_exact_freight_share(self):
        from accounting.balances import account_balance
        from accounting.models import Account

        line = self._priced_transit_sale()
        self._release_transit(line, 3)
        cost = self._transit_freight(line)
        returned = self._customer_return(line, 0, quantity=3)
        reversal = reverse_sales_return(returned, reversal_date=self.day, reason="Correction",
                                        idempotency_key="restore-cost", user=self.user)
        self.assertEqual(account_balance(Account.objects.get(code="1410"))["balance"], 0)
        self.assertEqual(account_balance(Account.objects.get(code="5100"))["balance"], Decimal("300.00"))
        adjustment = cost.valuation_adjustments.get(movement=reversal.inventory_movement)
        self.assertEqual(adjustment.journal_entry.lines.get(account__code="1410").credit, Decimal("1.00"))
        self._customer_return(line, 1, quantity=3)
        self.assertEqual(account_balance(Account.objects.get(code="5100"))["balance"], 0)

    def test_transit_return_tiny_freight_omits_only_the_zero_shares(self):
        for timing in (0, 3):
            with self.subTest(timing=timing):
                line = self._priced_transit_sale()
                self._release_transit(line, 3)
                if not timing:
                    cost = self._transit_freight(line, "0.01")
                returns = [self._customer_return(line, i) for i in range(3)]
                if timing:
                    cost = self._transit_freight(line, "0.01")
                adjustment = cost.valuation_adjustments.get(adjustment_type="SALES_RETURN")
                self.assertEqual(adjustment.amount_afn, Decimal("0.01"))
                self.assertEqual(adjustment.movement_id, returns[1].return_movement_id)
                self.assertFalse(cost.valuation_adjustments.filter(adjustment_type="ROUNDING_RESIDUAL").exists())

    def test_transit_return_loss_layer_is_restored_and_reversed(self):
        from accounting.balances import account_balance
        from accounting.models import Account
        from purchases.services import post_transit_purchase_return, reverse_purchase_return

        line = self._priced_transit_sale(units=4, sold=3)
        lot = line.transit_lot
        claim = post_transit_purchase_return(
            purchase=lot.purchase, transit_lot=lot, quantity=1, return_date=self.day,
            reason="One disputed unit", user=self.user, idempotency_key="loss-claim",
        )
        self._release_transit(line, 3)
        reverse_purchase_return(claim, reason="Supplier rejected claim", user=self.user,
                                idempotency_key="undo-loss-claim")
        first = self._customer_return(line, 0)
        loss = self._record_loss_after_completion(
            lot=lot, quantity=1, loss_date=self.day, reason="Confirmed lost",
            idempotency_key="loss-after-sale",
        )
        second = self._customer_return(line, 1, quantity=2)
        booked = loss.valuation_adjustments.get(adjustment_type="TRANSIT_SALE")
        shares = [loss.valuation_adjustments.get(movement=r.return_movement).amount_afn
                  for r in (first, second)]
        self.assertEqual(sum(shares), booked.amount_afn)
        self.assertEqual(account_balance(Account.objects.get(code="5100"))["balance"], 0)
        undone = reverse_sales_return(second, reversal_date=self.day, reason="Correction",
                                      idempotency_key="undo-loss-return", user=self.user)
        self.assertEqual(loss.valuation_adjustments.get(movement=undone.inventory_movement).amount_afn,
                         shares[1])

    def test_transit_return_adjustment_failure_rolls_back_the_whole_reversal(self):
        from sales.models import SalesReturnStatus
        from security.audit_chain import verify_audit_chain

        line = self._priced_transit_sale()
        self._release_transit(line, 3)
        cost = self._transit_freight(line)
        returned = self._customer_return(line, 0)
        before = (StockMovement.objects.count(), JournalEntry.objects.count(), cost.valuation_adjustments.count())
        kwargs = dict(reversal_date=self.day, reason="Correction", idempotency_key="undo-retry", user=self.user)
        with patch("sales.returns_services.reverse_journal", side_effect=RuntimeError("rollback")):
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                reverse_sales_return(returned, **kwargs)
        returned.refresh_from_db()
        self.assertEqual(returned.status, SalesReturnStatus.POSTED)
        self.assertEqual((StockMovement.objects.count(), JournalEntry.objects.count(),
                          cost.valuation_adjustments.count()), before)
        reversal = reverse_sales_return(returned, **kwargs)
        self.assertEqual(reverse_sales_return(returned, **kwargs).pk, reversal.pk)
        self.assertEqual(cost.valuation_adjustments.filter(adjustment_type="SALES_RETURN_REVERSAL").count(), 1)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_freight_after_a_reversed_return_tracks_the_reversal_journal(self):
        from accounting.balances import account_balance
        from accounting.models import Account

        line = self._priced_transit_sale()
        self._release_transit(line, 3)
        returned = self._customer_return(line, 0)
        reversal = reverse_sales_return(returned, reversal_date=self.day, reason="Correction",
                                        idempotency_key="before-freight", user=self.user)
        cost = self._transit_freight(line)
        adjustment = cost.valuation_adjustments.get(movement=reversal.inventory_movement)
        self.assertEqual(adjustment.adjustment_type, "SALES_RETURN_REVERSAL")
        self.assertEqual(adjustment.amount_afn,
                         cost.valuation_adjustments.get(movement=returned.return_movement).amount_afn)
        self.assertEqual(account_balance(Account.objects.get(code="5100"))["balance"], Decimal("300.00"))
        self._customer_return(line, 1, quantity=3)
        self.assertEqual(account_balance(Account.objects.get(code="5100"))["balance"], 0)
        self.assertEqual(account_balance(Account.objects.get(code="1410"))["balance"], Decimal("300.00"))

    def test_transit_return_refuses_reversed_cost_without_changing_stock(self):
        from accounting.services import reverse_journal
        from sales.returns_services import ReturnValidationError

        line = self._priced_transit_sale()
        self._release_transit(line, 3)
        reverse_journal(line.transit_allocation.cogs_journal, "Invalid source", self.user)
        journal_count = JournalEntry.objects.count()
        with self.assertRaisesRegex(ReturnValidationError, "COGS evidence"):
            self._customer_return(line, 0)
        self.assertFalse(line.sales_returns.exists())
        self.assertEqual(JournalEntry.objects.count(), journal_count)
        self.assertEqual(stock_for(self.product, self.warehouse), 0)

    def test_transit_sale_return_uses_historical_cost_and_reverses_without_fake_issue(self):
        purchase = self._purchase(document_number="PI-TR-RETURN-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        sale = create_sale(
            customer=self.customer, sale_date=date(2026, 2, 10),
            currency=self.usd, channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT,
            lines=[{
                "product": self.product, "unit": self.product.primary_uom,
                "quantity": 20, "unit_price": "120", "transit_lot": lot,
            }],
            user=self.user, document_number="SI-TR-RETURN-001",
        )
        finalize_sale(sale=sale, user=self.user)
        receive_transit(
            lot=lot, quantity=100, receipt_date=date(2026, 2, 12),
            user=self.user, idempotency_key="transit-return-receipt-001",
        )
        line = sale.lines.get()
        check = prepare_warehouse_check(
            sale_line=line, warehouse=self.warehouse, quantity=20,
            number="WC-TR-RETURN-001",
        )
        finalize_warehouse_check(check=check, user=self.user)
        self.assertEqual(stock_for(self.product, self.warehouse), 80)

        returned = create_sales_return(
            sale_line=line, warehouse=self.warehouse, quantity=2,
            return_date=date(2026, 2, 13), reason="Transit customer return",
            document_number="SR-TR-RETURN-001",
            idempotency_key="sales-return-transit-001", user=self.user,
        )
        self.assertIsNone(returned.inventory_return_id)
        self.assertEqual(returned.return_movement.movement_type, "SALES_RETURN")
        self.assertEqual(returned.return_movement.quantity, 2)
        self.assertEqual(returned.return_movement.unit_cost_afn, Decimal("7000.0000"))
        self.assertEqual(stock_for(self.product, self.warehouse), 82)
        self.assertEqual(
            returned.cogs_journal.lines.get(account__code="1410").debit,
            Decimal("14000.00"),
        )
        self.assertEqual(
            returned.cogs_journal.lines.get(account__code="5100").credit,
            Decimal("14000.00"),
        )
        self.assertEqual(
            JournalEntry.objects.filter(source_type="SALES_COGS_TRANSIT").count(), 1
        )
        self.assertEqual(
            StockMovement.objects.filter(
                product=self.product, movement_type="SALES_ISSUE"
            ).count(), 0
        )

        reversal = reverse_sales_return(
            returned, reversal_date=date(2026, 2, 14),
            reason="Reverse transit return", document_number="SRV-TR-RETURN-001",
            idempotency_key="sales-return-transit-reversal-001", user=self.user,
        )
        self.assertEqual(reversal.inventory_movement.movement_type, "SALES_ISSUE")
        self.assertEqual(reversal.inventory_movement.quantity, -2)
        self.assertEqual(stock_for(self.product, self.warehouse), 80)


    def test_transit_loss_is_final_reconciled_and_immutable(self):
        purchase = self._purchase(document_number="PI-TRANSIT-LOSS-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        with self.assertRaisesRegex(ValidationError, "only after all other owned goods"):
            TransitLossEvent.objects.create(
                lot=lot, quantity=2, loss_date=date(2026, 2, 2),
                reason="Premature loss report",
                idempotency_key="transit-loss-premature-001", created_by=self.user,
            )

        receive_transit(
            lot=lot, quantity=98, receipt_date=date(2026, 2, 2),
            user=self.user, idempotency_key="tlr1",
        )
        lot.refresh_from_db()
        loss = self._record_loss_after_completion(
            lot=lot, quantity=2, loss_date=date(2026, 2, 3),
            reason="Confirmed transport loss",
            idempotency_key="transit-loss-evidence-001", user=self.user,
        )
        self.assertEqual(loss.lot_id, lot.pk)
        self.assertEqual(loss.quantity, 2)
        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 0)
        self.assertEqual(lot.status, TransitLotStatus.CLOSED)
        with self.assertRaises(PostedImmutabilityError):
            loss.save()
        with self.assertRaises(PostedImmutabilityError):
            loss.delete()

    def test_transit_loss_must_equal_all_remaining_quantity(self):
        purchase = self._purchase(document_number="PI-TRANSIT-LOSS-BLOCK-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        receive_transit(
            lot=lot, quantity=90, receipt_date=date(2026, 2, 2),
            user=self.user, idempotency_key="tlp1",
        )
        lot.refresh_from_db()
        with self.assertRaisesRegex(TransitValidationError, "loss quantity must equal"):
            self._record_loss_after_completion(
                lot=lot, quantity=2, loss_date=date(2026, 2, 3),
                reason="Not yet reconciled", idempotency_key="transit-loss-partial-001",
                user=self.user,
            )
        self.assertEqual(lot.remaining_quantity, 10)
        self.assertEqual(TransitLossEvent.objects.filter(lot=lot).count(), 0)

    def test_landed_cost_guard_still_requires_purchase_wide_revaluation(self):
        purchase = self._purchase(document_number="PI-TRANSIT-LOSS-COST-001")
        post_purchase(purchase=purchase, user=self.user)
        line = purchase.lines.get()
        lot = GoodsInTransitLot.objects.get(purchase_line=line)
        self.assertEqual(_good_quantity_for_line(line, lot=lot), 100)
        receive_transit(
            lot=lot, quantity=98, receipt_date=date(2026, 2, 2),
            user=self.user, idempotency_key="tlc1",
        )
        lot.refresh_from_db()
        event = self._record_loss_after_completion(
            lot=lot, quantity=2, loss_date=date(2026, 2, 3),
            reason="Confirmed transport loss", idempotency_key="transit-loss-cost-001",
            user=self.user,
        )
        # The valuation replay now posts atomically with the loss evidence,
        # so the denominator becomes the reconciled good quantity.
        self.assertEqual(event.valuation_status, "POSTED")
        self.assertEqual(_good_quantity_for_line(line, lot=lot), 98)

    def test_transit_loss_rejects_loss_of_entire_purchase_line(self):
        purchase = self._purchase(document_number="PI-TRANSIT-LOSS-COST-002")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        with self.assertRaisesRegex(ValidationError, "leave at least one good unit"):
            TransitLossEvent.objects.create(
                lot=lot, quantity=100, loss_date=date(2026, 2, 2),
                reason="Entire lot confirmed lost",
                idempotency_key="transit-loss-cost-002", created_by=self.user,
            )

    def test_transit_loss_is_scoped_to_its_own_purchase_line(self):
        first_purchase = self._purchase(document_number="PI-TRANSIT-LOSS-SCOPE-001")
        second_purchase = self._purchase(document_number="PI-TRANSIT-LOSS-SCOPE-002")
        post_purchase(purchase=first_purchase, user=self.user)
        post_purchase(purchase=second_purchase, user=self.user)
        first_line = first_purchase.lines.get()
        second_line = second_purchase.lines.get()
        first_lot = GoodsInTransitLot.objects.get(purchase_line=first_line)
        second_lot = GoodsInTransitLot.objects.get(purchase_line=second_line)
        self.assertEqual(first_lot.product_id, second_lot.product_id)
        self.assertNotEqual(first_lot.purchase_line_id, second_lot.purchase_line_id)
        receive_transit(
            lot=first_lot, quantity=98, receipt_date=date(2026, 2, 2),
            user=self.user, idempotency_key="tls1",
        )
        first_lot.refresh_from_db()
        self._record_loss_after_completion(
            lot=first_lot, quantity=2, loss_date=date(2026, 2, 3),
            reason="Loss belongs only to first purchase",
            idempotency_key="transit-loss-scope-001", user=self.user,
        )
        self.assertEqual(_good_quantity_for_line(first_line, lot=first_lot), 98)
        self.assertEqual(_good_quantity_for_line(second_line, lot=second_lot), second_line.quantity)

    def test_record_transit_loss_is_idempotent_and_rejects_conflicts(self):
        purchase = self._purchase(document_number="PI-TRANSIT-LOSS-SERVICE-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        receive_transit(
            lot=lot, quantity=70, receipt_date=date(2026, 2, 2),
            user=self.user, idempotency_key="lsr1",
        )
        lot.refresh_from_db()
        first = self._record_loss_after_completion(
            lot=lot, quantity=30, loss_date=date(2026, 2, 3),
            reason="Final confirmed shortage", idempotency_key="loss-service-001",
            user=self.user,
        )
        with patch(
            "goods_in_transit.services.assert_posting_date_open",
            side_effect=TransitValidationError("period is closed"),
        ):
            retry = self._record_loss_after_completion(
                lot=lot, quantity=30, loss_date=date(2026, 2, 3),
                reason="Final confirmed shortage", idempotency_key="loss-service-001",
                user=self.user,
            )
        self.assertEqual(first.pk, retry.pk)
        self.assertEqual(TransitLossEvent.objects.filter(lot=lot).count(), 1)
        with self.assertRaisesRegex(TransitValidationError, "different loss evidence"):
            self._record_loss_after_completion(
                lot=lot, quantity=29, loss_date=date(2026, 2, 3),
                reason="Conflicting retry", idempotency_key="loss-service-001",
                user=self.user,
            )

    def test_transit_loss_rejects_conflicting_idempotency_and_pre_ownership_date(self):
        purchase = self._purchase(document_number="PI-TRANSIT-LOSS-SERVICE-002")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        receive_transit(
            lot=lot, quantity=98, receipt_date=date(2026, 2, 2),
            user=self.user, idempotency_key="lsd1",
        )
        lot.refresh_from_db()
        self._record_loss_after_completion(
            lot=lot, quantity=2, loss_date=date(2026, 2, 3),
            reason="Confirmed shortage", idempotency_key="loss-service-conflict-001",
            user=self.user,
        )
        with self.assertRaisesRegex(TransitValidationError, "different loss evidence"):
            self._record_loss_after_completion(
                lot=lot, quantity=3, loss_date=date(2026, 2, 3),
                reason="Confirmed shortage", idempotency_key="loss-service-conflict-001",
                user=self.user,
            )
        with self.assertRaisesRegex(TransitValidationError, "cannot precede company ownership"):
            self._record_loss_after_completion(
                lot=lot, quantity=1, loss_date=date(2026, 1, 31),
                reason="Invalid historical date", idempotency_key="loss-service-date-002",
                user=self.user,
            )

    def test_transit_loss_model_cannot_bypass_final_reconciliation(self):
        purchase = self._purchase(document_number="PI-TRANSIT-LOSS-MODEL-001")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        with self.assertRaisesRegex(ValidationError, "only after all other owned goods"):
            TransitLossEvent.objects.create(
                lot=lot, quantity=60, loss_date=date(2026, 2, 2),
                reason="Premature shortage", idempotency_key="loss-model-001",
                created_by=self.user,
            )
        receive_transit(
            lot=lot, quantity=40, receipt_date=date(2026, 2, 2),
            user=self.user, idempotency_key="lmr1",
        )
        lot.refresh_from_db()
        loss = TransitLossEvent.objects.create(
            lot=lot, quantity=60, loss_date=date(2026, 2, 3),
            reason="Final shortage", idempotency_key="loss-model-002",
            created_by=self.user,
        )
        self.assertEqual(loss.quantity, 60)
        with self.assertRaisesRegex(ValidationError, "only one final reconciled loss event"):
            TransitLossEvent.objects.create(
                lot=lot, quantity=1, loss_date=date(2026, 2, 4),
                reason="Second final event", idempotency_key="loss-model-003",
                created_by=self.user,
            )


    def _acceptance_financial_state(self):
        from accounting.models import JournalLine
        from core.models import IdempotencyRecord
        from customer_custody.models import CustomerOwnershipEntitlement
        from party_ledger.models import PartyLedgerAttribution
        from sales.models import Sale, SaleLine, WarehouseCheck
        from security.audit_chain import verify_audit_chain
        models = (GoodsInTransitLot, TransitSaleAllocation, TransitReceipt, TransitCustomerCustody,
                  Sale, SaleLine, WarehouseCheck, JournalEntry, JournalLine, StockMovement,
                  CustomerOwnershipEntitlement, CustomerCustodyEvent, PartyLedgerAttribution,
                  IdempotencyRecord)
        # Compare persisted fields, not just row counts, so balance or status
        # changes that leave the number of records unchanged cannot pass.
        return ([list(model.objects.order_by("pk").values()) for model in models],
                verify_audit_chain(), stock_for(self.product, self.warehouse))

    def _acceptance_fail_final_head_save(self, operation, entity):
        from security.models import AuditAction, AuditChainHead, AuditEvent
        from security.services import record_audit_event
        before = self._acceptance_financial_state()
        reached = []
        def fail_after_event_insert(**kwargs):
            self.assertEqual(kwargs["entity"], entity)
            self.assertEqual(kwargs["action"], AuditAction.POST)
            def reject_head(instance, *args, **save_kwargs):
                # The real writer has already inserted its final event.
                self.assertEqual(instance.last_event.entity, entity)
                self.assertTrue(AuditEvent.objects.filter(pk=instance.last_event_id).exists())
                reached.append(instance.last_event_id)
                raise RuntimeError("acceptance final audit head failure")
            with patch.object(AuditChainHead, "save", autospec=True, side_effect=reject_head):
                return record_audit_event(**kwargs)
        with patch("sales.services.record_audit_event", side_effect=fail_after_event_insert):
            with self.assertRaisesMessage(RuntimeError, "acceptance final audit head failure"):
                operation()
        self.assertEqual(len(reached), 1)
        self.assertEqual(self._acceptance_financial_state(), before)

    def _acceptance_transit_sale(self, suffix):
        purchase = self._purchase(document_number=f"PI-ACCEPT-{suffix}")
        post_purchase(purchase=purchase, user=self.user)
        lot = GoodsInTransitLot.objects.get(purchase_line=purchase.lines.get())
        sale = create_sale(
            customer=self.customer, sale_date=date(2026, 2, 10),
            currency=self.usd, channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT,
            lines=[{"product": self.product, "unit": self.product.primary_uom,
                    "quantity": 20, "unit_price": "120", "transit_lot": lot}],
            user=self.user, document_number=f"SI-ACCEPT-{suffix}",
        )
        return lot, sale

    def test_acceptance_transit_sale_final_audit_rollback(self):
        from security.models import AuditEvent, AuditAction
        lot, sale = self._acceptance_transit_sale("SALE")
        self._acceptance_fail_final_head_save(
            lambda: finalize_sale(sale=sale, user=self.user), "Sale")
        sale.refresh_from_db()
        lot.refresh_from_db()
        self.assertEqual(sale.status, SaleStatus.DRAFT)
        self.assertEqual(lot.remaining_quantity, 100)
        finalize_sale(sale=sale, user=self.user)
        sale.refresh_from_db()
        lot.refresh_from_db()
        self.assertEqual(sale.status, SaleStatus.FINALIZED)
        self.assertEqual(lot.remaining_quantity, 80)
        allocation = TransitSaleAllocation.objects.get(sale_line=sale.lines.get())
        self.assertEqual(allocation.quantity, 20)
        self.assertEqual(allocation.cogs_journal.lines.get(account__code="5100").debit, Decimal("2000.00"))
        self.assertEqual(allocation.cogs_journal.lines.get(account__code="1430").credit, Decimal("2000.00"))
        self.assertEqual(sale.journal_entry.total_debit, sale.journal_entry.total_credit)
        self.assertEqual(stock_for(self.product, self.warehouse), 0)
        before = self._acceptance_financial_state()
        finalize_sale(sale=sale, user=self.user)
        self.assertEqual(self._acceptance_financial_state(), before)
        self.assertEqual(AuditEvent.objects.filter(entity="Sale", entity_id=str(sale.pk), action=AuditAction.POST).count(), 1)

    def test_acceptance_transit_delivery_final_audit_rollback(self):
        from security.models import AuditEvent, AuditAction
        lot, sale = self._acceptance_transit_sale("DELIVERY")
        finalize_sale(sale=sale, user=self.user)
        receipt = receive_transit(lot=lot, quantity=90, receipt_date=date(2026, 2, 12),
                                  user=self.user, idempotency_key="acceptance-transit-receipt")
        self.assertEqual(receipt.company_quantity, 80)
        self.assertEqual(receipt.customer_custody_quantity, 10)
        entitlement = sale.lines.get().customer_ownership_entitlement
        check = prepare_warehouse_check(sale_line=sale.lines.get(), warehouse=self.warehouse,
                                        quantity=10, number="WC-ACCEPT-DELIVERY", user=self.user)
        self._acceptance_fail_final_head_save(
            lambda: finalize_warehouse_check(check=check, user=self.user), "WarehouseCheck")
        check.refresh_from_db()
        self.assertEqual(check.status, "DRAFT")
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 10)
        cogs = JournalEntry.objects.filter(source_type="SALES_COGS").count()
        finalize_warehouse_check(check=check, user=self.user)
        check.refresh_from_db()
        self.assertEqual(check.status, "FINALIZED")
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 0)
        self.assertEqual(stock_for(self.product, self.warehouse), 80)
        self.assertEqual(JournalEntry.objects.filter(source_type="SALES_COGS").count(), cogs)
        before = self._acceptance_financial_state()
        finalize_warehouse_check(check=check, user=self.user)
        self.assertEqual(self._acceptance_financial_state(), before)
        self.assertEqual(AuditEvent.objects.filter(entity="WarehouseCheck", entity_id=str(check.pk), action=AuditAction.POST).count(), 1)

    def test_acceptance_legacy_transit_bridge_final_audit_rollback(self):
        lot, sale = self._acceptance_transit_sale("LEGACY")
        finalize_sale(sale=sale, user=self.user)
        # Historical compatibility fixture, not a new production mutation path.
        receipt = TransitReceipt.objects.create(
            lot=lot, warehouse=self.warehouse, quantity=90,
            company_quantity=80, customer_custody_quantity=10,
            receipt_date=date(2026, 2, 12), idempotency_key="acceptance-legacy-receipt",
            created_by=self.user)
        TransitCustomerCustody.objects.create(
            receipt=receipt, sale_line=sale.lines.get(), customer=self.customer,
            warehouse=self.warehouse, quantity=10, receipt_date=date(2026, 2, 12))
        lot.remaining_quantity = 0
        lot.status = TransitLotStatus.OPEN
        lot.save(allow_state_transition=True, update_fields={"remaining_quantity", "status"})
        check = prepare_warehouse_check(sale_line=sale.lines.get(), warehouse=self.warehouse,
                                        quantity=5, number="WC-ACCEPT-LEGACY", user=self.user)
        self._acceptance_fail_final_head_save(
            lambda: finalize_warehouse_check(check=check, user=self.user), "WarehouseCheck")
        check.refresh_from_db()
        self.assertEqual(check.status, "DRAFT")
        self.assertFalse(CustomerCustodyEvent.objects.filter(
            idempotency_key=f"legacy-transit-custody:{sale.lines.get().pk}:{self.warehouse.pk}").exists())
        finalize_warehouse_check(check=check, user=self.user)
        entitlement = sale.lines.get().customer_ownership_entitlement
        self.assertEqual(custody_balance(entitlement=entitlement, warehouse=self.warehouse), 5)
        before = self._acceptance_financial_state()
        finalize_warehouse_check(check=check, user=self.user)
        self.assertEqual(self._acceptance_financial_state(), before)
