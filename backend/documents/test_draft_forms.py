from unittest.mock import patch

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
from sales.models import Sale, SaleStatus
from security.audit_chain import verify_audit_chain
from security.models import AuditEvent, Permission, Role, UserPermissionOverride, UserRoleAssignment
from security.session_service import register_login_session
from uom.services import create_uom
from warehouses.services import create_warehouse
from .models import DraftForm, NumberSequence


@override_settings(ERP_RBAC_ENFORCEMENT=True)
class DraftFormApiTests(TestCase):
    password = "draft-form-test-only"
    sales = "/api/v1/sales/draft-forms/"
    purchases = "/api/v1/purchases/draft-forms/"

    @classmethod
    def setUpTestData(cls):
        Currency.objects.create(code="AFN", name="Afghani", is_base=True)
        cls.customer = create_party(name="Form customer", is_customer=True)
        cls.supplier = create_party(name="Form supplier", is_supplier=True)
        cls.unit = create_uom(name="Form unit")
        cls.product = create_product(
            code="FORM-SKU", name="Form product", name_fa="کالا",
            category=create_category(name="Form category"), primary_uom=cls.unit,
        )
        cls.warehouse = create_warehouse(name="Form warehouse")

    def session(self, name, role="ACCOUNTANT"):
        user = get_user_model().objects.create_user(username=name, password=self.password)
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code=role))
        client = APIClient()
        self.assertTrue(client.login(username=name, password=self.password))
        register_login_session(user, client.session.session_key)
        return client, user

    def write(self, client, method, path, body, key):
        return getattr(client, method)(path, body, format="json", HTTP_IDEMPOTENCY_KEY=key)

    def financial_counts(self):
        return tuple(model.objects.count() for model in (JournalEntry, StockMovement, PartyLedgerAttribution))

    def purchase_form(self):
        return {
            "supplier": self.supplier.pk, "purchase_date": "2026-01-15", "warehouse": self.warehouse.pk,
            "currency": "AFN", "lines": [{"product": self.product.pk, "quantity": 2, "unit_price": "12.3456"}],
        }

    def sale_form(self):
        return {
            "customer": self.customer.pk, "sale_date": "2026-01-15", "currency": "AFN",
            "channel": "RETAIL", "payment_mode": "CREDIT",
            "lines": [{"product": self.product.pk, "unit": self.unit.pk, "quantity": 2, "unit_price": "12.3456"}],
        }

    def test_partial_lines_are_resumable_and_revisions_prevent_lost_updates(self):
        client, user = self.session("form-editor")
        before = self.financial_counts()
        initial = {"form": {"lines": [{"quantity": 1}], "sale_date": "2026-01-15"}}
        response = self.write(client, "post", self.sales, initial, "create-partial")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["revision"], 1)
        self.assertEqual(self.write(client, "post", self.sales, initial, "create-partial").data, response.data)
        pk = response.data["id"]
        self.assertEqual(DraftForm.objects.get(pk=pk).created_by, user)
        detail = f"{self.sales}{pk}/"
        self.assertEqual(client.get(detail).json()["form"], initial["form"])
        listing = client.get(self.sales, {"page_size": 1}).data
        self.assertEqual(listing["count"], 1)
        self.assertTrue(listing["can_create"])
        self.assertTrue(client.get(detail).data["can_edit"])
        self.assertTrue(client.get(detail).data["can_complete"])
        self.assertNotIn("form", listing["results"][0])
        self.assertEqual(client.get(self.sales, {"page_size": 101}).status_code, 400)
        incomplete = self.write(client, "post", detail + "complete/", {"revision": 1}, "complete-partial")
        self.assertEqual(incomplete.status_code, 400)

        updated = {"form": {"lines": [], "currency": "AFN"}, "revision": 1}
        missing_revision = self.write(client, "put", detail, {"form": {}}, "missing-revision")
        self.assertEqual(missing_revision.status_code, 400)
        replace = self.write(client, "put", detail, updated, "replace-partial")
        self.assertEqual(replace.status_code, 200, replace.data)
        self.assertEqual(replace.data, {"id": pk, "revision": 2})
        self.assertEqual(self.write(client, "put", detail, updated, "replace-partial").data, replace.data)
        stale = self.write(client, "put", detail, {"form": {"currency": "USD"}, "revision": 1}, "stale-edit")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(client.get(detail).json()["form"], updated["form"])
        self.assertEqual(NumberSequence.objects.count(), 0)
        self.assertEqual(Sale.objects.count(), 0)
        self.assertEqual(self.financial_counts(), before)

    def test_completion_calls_the_commercial_services_and_links_one_draft(self):
        client, user = self.session("form-completer")
        before = self.financial_counts()
        for route, form, model, draft_status in (
            (self.purchases, self.purchase_form(), Purchase, PurchaseStatus.DRAFT),
            (self.sales, self.sale_form(), Sale, SaleStatus.DRAFT),
        ):
            with self.subTest(route=route):
                response = self.write(client, "post", route, {"form": {}}, "blank-form")
                self.assertEqual(response.status_code, 201, response.data)
                detail = f"{route}{response.data['id']}/"
                self.assertEqual(self.write(
                    client, "put", detail, {"form": form, "revision": 1}, "prepared-form",
                ).status_code, 200)
                self.assertEqual(model.objects.count(), 0)
                completed = self.write(client, "post", detail + "complete/", {"revision": 2}, "complete-form")
                self.assertEqual(completed.status_code, 200, completed.data)
                same = self.write(client, "post", detail + "complete/", {"revision": 2}, "complete-form")
                different_key = self.write(client, "post", detail + "complete/", {"revision": 2}, "repeat-form")
                self.assertEqual(same.data, completed.data)
                self.assertEqual(different_key.data, completed.data)
                draft = model.objects.get(pk=completed.data["id"])
                self.assertEqual(draft.status, draft_status)
                self.assertEqual(draft.created_by, user)
                self.assertEqual(model.objects.count(), 1)
                saved = client.get(detail).json()
                self.assertEqual(saved["draft_id"], draft.pk)
                self.assertEqual(saved["revision"], 3)
                self.assertIsNotNone(saved["completed_at"])
                self.assertFalse(saved["can_edit"])
                self.assertFalse(saved["can_complete"])
                self.assertEqual(self.write(
                    client, "put", detail, {"form": {}, "revision": 3}, "finished-form-edit",
                ).status_code, 409)
        self.assertEqual(self.financial_counts(), before)
        self.assertEqual(AuditEvent.objects.filter(user=user, entity="DraftForm").count(), 6)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_forms_are_scoped_to_their_owner_and_permission_and_draft_kind(self):
        owner, user = self.session("form-owner")
        other, _ = self.session("form-other")
        response = self.write(owner, "post", self.sales, {"form": {"currency": "AFN"}}, "owner-form")
        self.assertEqual(response.status_code, 201, response.data)
        pk = response.data["id"]
        detail = f"{self.sales}{pk}/"
        self.assertEqual(other.get(self.sales).data["count"], 0)
        self.assertEqual(other.get(detail).status_code, 403)
        self.assertEqual(self.write(other, "post", detail + "complete/", {"revision": 1}, "other-form").status_code, 403)
        self.assertEqual(owner.get(f"{self.purchases}{pk}/").status_code, 403)
        UserPermissionOverride.objects.create(
            user=user, permission=Permission.objects.get(key="sales.document.edit_draft"), effect="DENY",
        )
        self.assertEqual(self.write(owner, "put", detail, {"form": {}, "revision": 1}, "edit-denied").status_code, 403)
        self.assertEqual(owner.get(detail).status_code, 200)
        self.assertFalse(owner.get(detail).data["can_edit"])
        csrf_client = APIClient(enforce_csrf_checks=True)
        csrf_client.cookies = owner.cookies
        self.assertEqual(self.write(csrf_client, "post", self.sales, {"form": {}}, "csrf-required").status_code, 403)
        keeper, keeper_user = self.session("form-keeper", role="WAREHOUSE_KEEPER")
        UserRoleAssignment.objects.create(user=keeper_user, role=Role.objects.get(code="ACCOUNTANT"))
        self.assertEqual(keeper.get(self.sales).status_code, 403)
        self.assertEqual(self.write(keeper, "post", self.sales, {"form": {}}, "keeper-form").status_code, 403)

    def test_resumed_references_respect_the_individual_master_permissions(self):
        client, user = self.session("form-reference-label-reader")
        response = self.write(client, "post", self.sales, {"form": self.sale_form()}, "labels-form")
        self.assertEqual(response.status_code, 201, response.data)
        detail = f"{self.sales}{response.data['id']}/"
        labels = client.get(detail).data["reference_labels"]
        self.assertEqual(labels[f"customer:{self.customer.pk}"]["name"], self.customer.name)
        self.assertEqual(labels[f"product:{self.product.pk}"]["code"], self.product.code)
        UserPermissionOverride.objects.create(
            user=user, permission=Permission.objects.get(key="parties.party.view"), effect="DENY",
        )
        labels = client.get(detail).data["reference_labels"]
        self.assertNotIn(f"customer:{self.customer.pk}", labels)
        self.assertIn(f"product:{self.product.pk}", labels)

    def test_invalid_payload_and_completion_audit_failure_leave_form_resumable(self):
        client, _ = self.session("form-retry")
        for form in ({"owner": 1}, {"lines": [{"unit_price": 12.34}]}, {"total": "12.0000"}):
            self.assertEqual(self.write(client, "post", self.purchases, {"form": form}, "bad-form").status_code, 400)
        prepared = self.write(client, "post", self.purchases, {"form": self.purchase_form()}, "retry-form")
        self.assertEqual(prepared.status_code, 201, prepared.data)
        detail = f"{self.purchases}{prepared.data['id']}/"
        before = self.financial_counts()
        with patch("documents.draft_forms._record_change", side_effect=RuntimeError("fixture audit failure")):
            failed = self.write(client, "post", detail + "complete/", {"revision": 1}, "retry-complete")
            self.assertEqual(failed.status_code, 500)
        self.assertEqual(Purchase.objects.count(), 0)
        self.assertEqual(NumberSequence.objects.count(), 0)
        self.assertIsNone(client.get(detail).json()["completed_at"])
        self.assertEqual(self.write(client, "post", detail + "complete/", {"revision": 1}, "retry-complete").status_code, 200)
        self.assertEqual(Purchase.objects.count(), 1)
        self.assertEqual(self.financial_counts(), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_currency_selector_is_bounded_independent_and_excludes_inactive_currencies(self):
        client, user = self.session("form-currencies")
        Currency.objects.create(code="USD", name="US Dollar")
        Currency.objects.create(code="EUR", name="Euro", is_active=False)
        purchase_route = self.purchases + "currencies/"
        sale_route = self.sales + "currencies/"
        response = client.get(purchase_route, {"page_size": 1, "page": 2})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, {
            "count": 2, "page": 2, "page_size": 1, "results": [{"code": "USD", "name": "US Dollar"}],
        })
        self.assertEqual(client.get(purchase_route, {"q": "EUR"}).data["count"], 0)
        self.assertEqual(client.get(sale_route, {"q": "dollar"}).data["results"], [{"code": "USD", "name": "US Dollar"}])
        UserPermissionOverride.objects.create(
            user=user, permission=Permission.objects.get(key="sales.document.create"), effect="DENY",
        )
        self.assertEqual(client.get(sale_route).status_code, 403)
        self.assertEqual(client.get(purchase_route).status_code, 200)
