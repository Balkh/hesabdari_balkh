"""Exercise the two PostgreSQL lock orders used by Transit claims."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection, connections, transaction

from products.models import Product
from purchases import landed_cost_reversal
from purchases.models import Purchase
from security.test_support import AuditTriggerAwareTransactionTestCase

from .models import GoodsInTransitLot
from .test_supplier_freight import _FreightFixture


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
class SupplierFreightLockTests(_FreightFixture, AuditTriggerAwareTransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    @staticmethod
    def _race(first, second):
        def run(operation):
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '10s'")
                    operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = [workers.submit(run, operation) for operation in (first, second)]
            for outcome in outcomes:
                outcome.result(timeout=30)

    def test_receipt_and_cost_reversal_can_each_commit_while_a_claim_is_pending(self):
        # Start with the two outer locks acquired on separate connections.
        # The receipt must never wait for the purchase while holding the lot.
        ready = Barrier(2, timeout=10)

        def receive():
            GoodsInTransitLot.objects.select_for_update().get(pk=self.lot.pk)
            ready.wait()
            self._receive(6)

        def claim():
            Purchase.objects.select_for_update().get(pk=self.lot.purchase_id)
            ready.wait()
            self._claim(2)

        self._race(receive, claim)
        self._balances("200", "600")
        cost = self._freight()
        self._balances("207.50", "622.50")

        # The reversal has locked the cost document and is about to lock
        # the product. The competing claim must be able to commit its FK.
        check_activity = landed_cost_reversal._assert_no_later_activity

        def after_document_lock(*, document):
            ready.wait()
            check_activity(document=document)

        def reverse_cost():
            landed_cost_reversal.reverse_landed_cost(
                cost_document=cost, reversal_date=self.day, reason="Correct freight",
                user=self.user, idempotency_key="undo-cost",
            )

        def final_claim():
            Product.objects.select_for_update().get(pk=self.product.pk)
            ready.wait()
            self._claim(2, key="final-claim")

        with patch.object(landed_cost_reversal, "_assert_no_later_activity", after_document_lock):
            self._race(final_claim, reverse_cost)
        self._balances("0", "600")
        self.assertEqual(self.lot.purchase_returns.count(), 2)
