"""Authorization and projection regressions for the purchase and sale draft reads."""
from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounting.models import JournalEntry
from categories.services import create_category
from currencies.models import Currency
from inventory.models import StockMovement
from parties.services import create_party
from party_ledger.models import PartyLedgerAttribution
from products.services import create_product
from purchases.models import Purchase, PurchaseStatus
from purchases.services import create_purchase
from sales.models import PaymentMode, Sale, SaleStatus, SalesChannel
from sales.services import create_sale
from security.audit_chain import verify_audit_chain
from security.models import AuditEvent, Permission, Role, UserPermissionOverride, UserRoleAssignment
from security.session_service import register_login_session
from uom.services import create_uom
from warehouses.services import create_warehouse


@override_settings(ERP_RBAC_ENFORCEMENT=True)
class DraftDocumentApiTests(TestCase):
    password = "draft-api-fixture"
    identity_fields = {"id", "document_number", "document_date", "status", "currency_code"}

    @classmethod
    def setUpTestData(cls):
        day = date(2026, 1, 15)
        currency = Currency.objects.create(code="AFN", name="Afghani", is_base=True)
        warehouse = create_warehouse(name="Draft fixture warehouse")
        supplier = create_party(name="Fixture supplier", is_supplier=True)
        customer = create_party(name="Fixture customer", is_customer=True)
        unit = create_uom(name="Draft fixture unit")
        product = create_product(code="DRAFT-SKU", name="Draft fixture product", name_fa="کالا",
                                 category=create_category(name="Draft fixture category"), primary_uom=unit)
        line = {"product": product, "quantity": 2, "unit_price": "12.3456"}
        cls.purchase = create_purchase(
            supplier=supplier, purchase_date=day, currency=currency, warehouse=warehouse,
            lines=[line], document_number="PI-READ-DRAFT",
        )
        cls.sale = create_sale(
            customer=customer, sale_date=day, currency=currency, channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT, lines=[{**line, "unit": unit}], document_number="SI-READ-DRAFT",
        )
        cls.next_purchase = create_purchase(
            supplier=supplier, purchase_date=day, currency=currency, warehouse=warehouse,
            lines=[line], document_number="PI-OTHER-DRAFT",
        )
        # Terminal-state fixtures exercise read isolation independently of posting.
        cls.posted = Purchase.objects.create(
            document_number="PI-READ-POSTED", supplier=supplier, purchase_date=day,
            warehouse=warehouse, currency=currency, exchange_rate="1.0000", rate_date=day,
            status=PurchaseStatus.POSTED,
        )
        cls.finalized = Sale.objects.create(
            document_number="SI-READ-FINAL", customer=customer, sale_date=day,
            currency=currency, channel=SalesChannel.WHOLESALE, payment_mode=PaymentMode.CREDIT,
            status=SaleStatus.FINALIZED,
        )

    def session(self, username, role, *, register=True):
        user = get_user_model().objects.create_user(username=username, password=self.password)
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code=role))
        client = APIClient()
        self.assertTrue(client.login(username=username, password=self.password))
        if register:
            register_login_session(user, client.session.session_key)
        return client, user

    def test_draft_only_reads_have_bounded_identity_projection_and_no_financial_effect(self):
        client, _ = self.session("draft-reader", "ACCOUNTANT")
        financial_models = (JournalEntry, StockMovement, PartyLedgerAttribution)
        before = tuple(model.objects.count() for model in financial_models)
        for domain, draft, terminal, detail_fields in (
            ("purchases", self.purchase, self.posted, {"delivery_mode"}),
            ("sales", self.sale, self.finalized, {"sale_type", "channel", "payment_mode"}),
        ):
            with self.subTest(domain=domain):
                url = f"/api/v1/{domain}/drafts/"
                page = client.get(url, {"q": "read", "page_size": 1})
                self.assertEqual(page.status_code, 200, page.data)
                self.assertEqual(page.data, {
                    "count": 1, "page": 1, "page_size": 1,
                    "results": [{
                        "id": draft.pk, "document_number": draft.document_number,
                        "document_date": date(2026, 1, 15), "status": "DRAFT", "currency_code": "AFN",
                    }],
                })
                details = client.get(f"{url}{draft.pk}/")
                self.assertEqual(details.status_code, 200, details.data)
                self.assertEqual(set(details.data), self.identity_fields | detail_fields)
                self.assertEqual(details.json()["document_date"], "2026-01-15")
                self.assertEqual(client.head(f"{url}{draft.pk}/").status_code, 200)
                terminal_response = client.get(f"{url}{terminal.pk}/")
                absent = client.get(f"{url}999999999/")
                self.assertEqual(absent.status_code, 403)
                self.assertEqual(terminal_response.status_code, absent.status_code)
                self.assertEqual(terminal_response.data, absent.data)
                self.assertEqual(client.post(url, {"status": "POSTED"}, format="json").status_code, 403)
                self.assertEqual(client.patch(f"{url}{draft.pk}/", {"status": "POSTED"}, format="json").status_code, 403)
                draft.refresh_from_db()
                self.assertEqual(draft.status, "DRAFT")
        self.assertEqual(tuple(model.objects.count() for model in financial_models), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_ordered_pagination_and_strict_query(self):
        client, _ = self.session("draft-page", "ACCOUNTANT")
        url = "/api/v1/purchases/drafts/"
        for page, expected in ((1, self.next_purchase), (2, self.purchase)):
            result = client.get(url, {"page": page, "page_size": 1}).data
            self.assertEqual(result["count"], 2)
            self.assertEqual([item["id"] for item in result["results"]], [expected.pk])
        for query in ("page_size=101", "page=0", "q=read&q=other", "active=true", "status=POSTED"):
            self.assertEqual(client.get(url + "?" + query).status_code, 400)

    def test_live_permissions_for_both_domains_and_restrictive_keeper_scope(self):
        url = "/api/v1/purchases/drafts/"
        detail = f"{url}{self.purchase.pk}/"
        unregistered, _ = self.session("draft-unregistered", "ACCOUNTANT", register=False)
        self.assertEqual(APIClient().get(url).status_code, 403)
        self.assertEqual(unregistered.get(detail).status_code, 403)
        with self.settings(ERP_RBAC_ENFORCEMENT=False, ERP_RBAC_ALLOW_AUTHENTICATED_ONLY=True):
            self.assertEqual(unregistered.get(url).status_code, 403)

        client, user = self.session("draft-deny", "ACCOUNTANT")
        self.assertEqual(client.get(detail).status_code, 200)
        UserPermissionOverride.objects.create(
            user=user, permission=Permission.objects.get(key="purchases.document.view"), effect="DENY",
        )
        self.assertEqual(client.get(url).status_code, 403)
        self.assertEqual(client.get(detail).status_code, 403)
        self.assertEqual(client.get(f"/api/v1/sales/drafts/{self.sale.pk}/").status_code, 200)

        keeper, user = self.session("draft-keeper", "WAREHOUSE_KEEPER")
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code="ACCOUNTANT"))
        for domain, draft in (("purchases", self.purchase), ("sales", self.sale)):
            route = f"/api/v1/{domain}/drafts/"
            self.assertEqual(keeper.get(route).status_code, 403)
            self.assertEqual(keeper.get(f"{route}{draft.pk}/").status_code, 403)
        self.assertTrue(AuditEvent.objects.filter(
            user=user, reason="KEEPER_DRAFT_DOCUMENT_VIEW_RESTRICTED",
        ).exists())
