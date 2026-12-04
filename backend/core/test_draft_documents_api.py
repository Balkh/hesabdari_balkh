"""Authorization and projection regressions for the purchase and sale draft reads."""
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounting.models import JournalEntry, PostedImmutabilityError
from categories.services import create_category
from core.models import IdempotencyRecord
from currencies.models import Currency
from documents.models import NumberSequence
from inventory.models import StockMovement
from parties.services import create_party
from party_ledger.models import PartyLedgerAttribution
from products.services import create_product
from purchases.models import Purchase, PurchaseStatus
from purchases.services import create_purchase
from sales.models import PaymentMode, Sale, SaleLine, SaleStatus, SalesChannel
from sales.services import SalesValidationError, create_sale, finalize_sale
from security.audit_chain import verify_audit_chain
from security.models import AuditChainHead, AuditEvent, Permission, Role, UserPermissionOverride, UserRoleAssignment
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
        cls.warehouse = create_warehouse(name="Draft fixture warehouse")
        cls.supplier = create_party(name="Fixture supplier", is_supplier=True)
        cls.customer = create_party(name="Fixture customer", is_customer=True)
        cls.unit = create_uom(name="Draft fixture unit")
        cls.product = create_product(code="DRAFT-SKU", name="Draft fixture product", name_fa="کالا",
                                     category=create_category(name="Draft fixture category"), primary_uom=cls.unit)
        line = {"product": cls.product, "quantity": 2, "unit_price": "12.3456"}
        cls.purchase = create_purchase(
            supplier=cls.supplier, purchase_date=day, currency=currency, warehouse=cls.warehouse,
            lines=[line], document_number="PI-READ-DRAFT",
        )
        cls.sale = create_sale(
            customer=cls.customer, sale_date=day, currency=currency, channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT, lines=[{**line, "unit": cls.unit}], document_number="SI-READ-DRAFT",
        )
        cls.next_purchase = create_purchase(
            supplier=cls.supplier, purchase_date=day, currency=currency, warehouse=cls.warehouse,
            lines=[line], document_number="PI-OTHER-DRAFT",
        )
        # Terminal-state fixtures exercise read isolation independently of posting.
        cls.posted = Purchase.objects.create(
            document_number="PI-READ-POSTED", supplier=cls.supplier, purchase_date=day,
            warehouse=cls.warehouse, currency=currency, exchange_rate="1.0000", rate_date=day,
            status=PurchaseStatus.POSTED,
        )
        cls.finalized = Sale.objects.create(
            document_number="SI-READ-FINAL", customer=cls.customer, sale_date=day,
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

    def purchase_input(self):
        return {
            "supplier": self.supplier.pk, "warehouse": self.warehouse.pk, "currency": "AFN",
            "purchase_date": "2026-01-15",
            "lines": [{"product": self.product.pk, "quantity": 2, "unit_price": "12.3456"}],
        }

    def sale_input(self):
        return {
            "customer": self.customer.pk, "currency": "AFN", "sale_date": "2026-01-15",
            "channel": "WHOLESALE", "payment_mode": "CREDIT",
            "lines": [{"product": self.product.pk, "unit": self.unit.pk, "quantity": 2, "unit_price": "12.3456"}],
        }

    def test_draft_only_reads_have_bounded_identity_projection_and_no_financial_effect(self):
        client, _ = self.session("draft-reader", "ACCOUNTANT")
        financial_models = (JournalEntry, StockMovement, PartyLedgerAttribution)
        before = tuple(model.objects.count() for model in financial_models)
        for domain, draft, terminal, detail_fields in (
            ("purchases", self.purchase, self.posted, {"delivery_mode", "edit_fields", "reference_labels"}),
            ("sales", self.sale, self.finalized,
             {"sale_type", "channel", "payment_mode", "edit_fields", "reference_labels", "review_version"}),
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
                options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "read-must-not-post"}
                self.assertEqual(client.post(url, {"status": "POSTED"}, **options).status_code, 400)
                self.assertEqual(client.patch(f"{url}{draft.pk}/", {"status": "POSTED"}, **options).status_code, 400)
                draft.refresh_from_db()
                self.assertEqual(draft.status, "DRAFT")
        self.assertEqual(tuple(model.objects.count() for model in financial_models), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_sale_submission_freezes_the_audited_version_and_lists_it_for_review(self):
        client, user = self.session("sale-submit", "ACCOUNTANT")
        draft_route = f"/api/v1/sales/drafts/{self.sale.pk}/"
        queue = "/api/v1/sales/submitted/"
        version = client.get(draft_route).data["review_version"]
        self.assertRegex(version, r"^[0-9a-f]{64}$")
        models = (JournalEntry, StockMovement, PartyLedgerAttribution)
        before = tuple(model.objects.count() for model in models)
        for key in ("submit-sale", "submit-sale", "submit-sale-again"):
            response = client.post(draft_route + "submit/", {"version": version}, format="json", HTTP_IDEMPOTENCY_KEY=key)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data, {"id": self.sale.pk})
        self.sale.refresh_from_db()
        self.assertEqual((self.sale.status, self.sale.submitted_by, self.sale.submitted_version),
                         (SaleStatus.SUBMITTED, user, version))
        event = AuditEvent.objects.get(entity="Sale", entity_id=str(self.sale.pk), reason="Submitted for review")
        self.assertEqual(event.user, user)
        self.assertEqual(event.previous_state["status"], SaleStatus.DRAFT)
        self.assertEqual(event.new_state["status"], SaleStatus.SUBMITTED)
        self.assertEqual(event.new_state["submitted_version"], version)
        self.assertEqual(event.previous_state["lines"], event.new_state["lines"])
        self.assertEqual(client.get("/api/v1/sales/drafts/").data["results"], [])
        response = client.get(queue, {"q": "read", "page_size": 1})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"], [{
            "id": self.sale.pk, "document_number": self.sale.document_number, "document_date": self.sale.sale_date,
            "status": SaleStatus.SUBMITTED, "currency_code": "AFN", "submitted_at": self.sale.submitted_at,
        }])
        self.assertEqual(client.get(queue, {"q": "final"}).data["results"], [])
        self.assertEqual(client.get(queue, {"page_size": 101}).status_code, 400)
        detail = client.get(draft_route)
        self.assertEqual(detail.data["status"], SaleStatus.SUBMITTED)
        self.assertEqual(detail.data["review_fields"]["lines"][0]["unit_price"], "12.3456")
        self.assertEqual(detail.data["submission"], {
            "submitted_at": self.sale.submitted_at, "submitted_by": user.username, "version": version,
            "subtotal": "24.69", "total_discount": "0.00", "total": "24.69", "source_form": None,
        })
        self.assertNotIn("edit_fields", detail.data)
        self.assertNotIn("review_version", detail.data)
        self.assertEqual(client.patch(draft_route, {"channel": "RETAIL"}, format="json",
                                      HTTP_IDEMPOTENCY_KEY="locked-sale").status_code, 403)
        with self.assertRaises(SalesValidationError):
            finalize_sale(sale=self.sale, user=user)
        line = self.sale.lines.get()
        for change in (
            lambda: Sale.objects.filter(pk=self.sale.pk).update(channel="RETAIL"),
            self.sale.delete, lambda: self.sale.save(update_fields=["channel"]),
            lambda: self.sale.lines.update(unit_price=Decimal("1.00")),
            self.sale.lines.all().delete, line.delete, line.save,
            lambda: SaleLine.objects.bulk_create([SaleLine(sale=self.sale)]),
        ):
            with self.assertRaises(PostedImmutabilityError):
                change()
        self.assertEqual(tuple(model.objects.count() for model in models), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_submitted_detail_preserves_source_form_scope_and_exact_commercial_version(self):
        owner, owner_user = self.session("sale-origin-owner", "ACCOUNTANT")
        forms = "/api/v1/sales/draft-forms/"
        result = owner.post(forms, {"form": self.sale_input()}, format="json", HTTP_IDEMPOTENCY_KEY="origin-create")
        self.assertEqual(result.status_code, 201, result.data)
        source_url = f"{forms}{result.data['id']}/"
        sale = owner.post(source_url + "complete/", {"revision": result.data["revision"]},
                          format="json", HTTP_IDEMPOTENCY_KEY="origin-complete")
        self.assertEqual(sale.status_code, 200, sale.data)
        route = f"/api/v1/sales/drafts/{sale.data['id']}/"
        change = owner.patch(route, {"channel": "RETAIL"}, format="json", HTTP_IDEMPOTENCY_KEY="revised-sale")
        self.assertEqual(change.status_code, 200, change.data)
        version = owner.get(route).data["review_version"]
        submitted = owner.post(route + "submit/", {"version": version}, format="json", HTTP_IDEMPOTENCY_KEY="origin-submit")
        self.assertEqual(submitted.status_code, 200, submitted.data)

        with self.assertLogs("core.requests", level="INFO") as logs:
            owner_detail = owner.get(route).data
        self.assertTrue(any(f"sale_id={sale.data['id']} user_id={owner_user.pk}" in entry for entry in logs.output))
        origin = owner.get(source_url).data
        self.assertEqual(owner_detail["submission"]["source_form"], {"id": origin["id"], "revision": origin["revision"]})
        self.assertEqual(owner_detail["submission"]["version"], version)
        self.assertEqual(owner_detail["review_fields"]["channel"], "RETAIL")
        self.assertEqual(origin["form"]["channel"], "WHOLESALE")
        self.assertFalse(origin["can_edit"])
        self.assertFalse(origin["can_complete"])

        other, other_user = self.session("sale-origin-other", "ACCOUNTANT")
        self.assertEqual(other.get(route).data["submission"], {**owner_detail["submission"], "source_form": None})
        self.assertEqual(other.get(source_url).status_code, 403)
        for key in ("sales.document.edit_draft", "sales.document.submit"):
            UserPermissionOverride.objects.create(
                user=other_user, permission=Permission.objects.get(key=key), effect="DENY",
            )
        summary = other.get(route)
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(set(summary.data), self.identity_fields | {"sale_type", "channel", "payment_mode"})
        self.assertEqual(other.get("/api/v1/sales/submitted/").data["count"], 1)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_sale_submission_rejects_stale_versions_and_rolls_back_failed_audit(self):
        client, _ = self.session("sale-submit-stale", "ACCOUNTANT")
        draft = f"/api/v1/sales/drafts/{self.sale.pk}/"
        route = draft + "submit/"
        first_version = client.get(draft).data["review_version"]
        edit = client.patch(draft, {"channel": "RETAIL"}, format="json", HTTP_IDEMPOTENCY_KEY="edit-prior-to-submit")
        self.assertEqual(edit.status_code, 200, edit.data)
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "review-retry"}
        self.assertEqual(client.post(route, {"version": first_version}, **options).status_code, 409)
        version = client.get(draft).data["review_version"]
        self.assertNotEqual(version, first_version)
        self.assertEqual(client.post(route, {"version": version, "status": "FINALIZED"}, **options).status_code, 400)
        self.assertEqual(client.post(route, {"version": version + "\n"}, **options).status_code, 400)
        self.assertEqual(client.post(route, {"version": version}, format="json").status_code, 400)
        keys = IdempotencyRecord.objects.count()
        with patch.object(AuditChainHead, "save", side_effect=RuntimeError("fixture audit rollback")):
            self.assertEqual(client.post(route, {"version": version}, **options).status_code, 500)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.status, SaleStatus.DRAFT)
        self.assertIsNone(self.sale.submitted_at)
        self.assertEqual(IdempotencyRecord.objects.count(), keys)
        self.assertEqual(client.post(route, {"version": version}, **options).status_code, 200)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_sale_review_permissions_and_required_validation_are_independent_of_editing(self):
        client, user = self.session("sale-review-only", "ACCOUNTANT")
        draft = f"/api/v1/sales/drafts/{self.sale.pk}/"
        route = draft + "submit/"
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "review-validation"}
        UserPermissionOverride.objects.create(
            user=user, permission=Permission.objects.get(key="sales.document.edit_draft"), effect="DENY",
        )
        detail = client.get(draft)
        version = detail.data["review_version"]
        self.assertNotIn("edit_fields", detail.data)
        self.assertIn("review_fields", detail.data)
        csrf_client = APIClient(enforce_csrf_checks=True)
        csrf_client.cookies = client.cookies
        self.assertEqual(csrf_client.post(route, {"version": version}, **options).status_code, 403)
        Sale.objects.filter(pk=self.sale.pk).update(total=Decimal("0.00"))
        version = client.get(draft).data["review_version"]
        self.assertEqual(client.post(route, {"version": version}, **options).status_code, 400)
        UserPermissionOverride.objects.create(
            user=user, permission=Permission.objects.get(key="sales.document.submit"), effect="DENY",
        )
        self.assertNotIn("review_version", client.get(draft).data)
        self.assertNotIn("review_fields", client.get(draft).data)
        self.assertEqual(client.post(route, {"version": version}, **options).status_code, 403)
        self.assertEqual(client.get("/api/v1/sales/submitted/").status_code, 200)
        keeper, user = self.session("sale-review-keeper", "WAREHOUSE_KEEPER")
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code="ACCOUNTANT"))
        self.assertEqual(keeper.get("/api/v1/sales/submitted/").status_code, 403)
        self.assertEqual(keeper.post(route, {"version": version}, **options).status_code, 403)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.status, SaleStatus.DRAFT)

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

    def test_create_both_drafts_and_edit_purchase_with_idempotent_retries(self):
        client, user = self.session("draft-writer", "ACCOUNTANT")
        financial_models = (JournalEntry, StockMovement, PartyLedgerAttribution)
        before = tuple(model.objects.count() for model in financial_models)
        for domain, model, payload in (
            ("purchases", Purchase, self.purchase_input()),
            ("sales", Sale, self.sale_input()),
        ):
            with self.subTest(domain=domain):
                url = f"/api/v1/{domain}/drafts/"
                options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "initial-draft"}
                response = client.post(url, payload, **options)
                self.assertEqual(response.status_code, 201, response.data)
                self.assertEqual(client.post(url, payload, **options).data, response.data)
                conflict = client.post(url, {**payload, "lines": [dict(payload["lines"][0], quantity=3)]}, **options)
                self.assertEqual(conflict.status_code, 409)
                draft = model.objects.get(pk=response.data["id"])
                self.assertEqual(draft.created_by, user)
                self.assertEqual(draft.status, "DRAFT")
                self.assertEqual(draft.lines.get().unit_price, Decimal("12.3456"))
                self.assertEqual(model.objects.filter(created_by=user).count(), 1)
                self.assertEqual(AuditEvent.objects.filter(
                    user=user, action="CREATE", entity=model.__name__, entity_id=str(draft.pk),
                ).count(), 1)

        purchase = Purchase.objects.get(created_by=user)
        route = f"/api/v1/purchases/drafts/{purchase.pk}/"
        edit = {"lines": [{"product": self.product.pk, "quantity": 3, "unit_price": "17.1234"}]}
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "edit-lines"}
        response = client.patch(route, edit, **options)
        self.assertEqual(response.status_code, 200, response.data)
        first_line = purchase.lines.get()
        self.assertEqual(first_line.quantity, 3)
        self.assertEqual(first_line.unit_price, Decimal("17.1234"))
        self.assertEqual(client.patch(route, edit, **options).data, response.data)
        self.assertEqual(purchase.lines.get().pk, first_line.pk)
        self.assertEqual(AuditEvent.objects.filter(
            user=user, action="UPDATE", entity="Purchase", entity_id=str(purchase.pk),
        ).count(), 1)
        self.assertEqual(tuple(model.objects.count() for model in financial_models), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_write_validation_and_rollback_preserve_number_and_retry_key(self):
        client, _ = self.session("draft-validation", "ACCOUNTANT")
        url = "/api/v1/purchases/drafts/"
        payload = self.purchase_input()
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "recoverable-draft"}
        self.assertEqual(client.post(url, payload, format="json").status_code, 400)
        for data in (
            {"lines": []}, {"purchase_date": "2026-1-15"}, {"supplier": True},
            {"description": 5}, {"document_number": "CLIENT-NUMBER"}, {"total": "0.00"},
            {"lines": [dict(payload["lines"][0], unit_price=12.34)]},
            {"lines": [dict(payload["lines"][0], unit_price="12.34567")]},
            {"lines": [dict(payload["lines"][0], price_ignored="12.0000")]},
        ):
            with self.subTest(data=data):
                self.assertEqual(client.post(url, {**payload, **data}, **options).status_code, 400)
        previous_count = Purchase.objects.count()
        previous_keys = IdempotencyRecord.objects.count()
        previous_numbers = NumberSequence.objects.count()
        with patch.object(AuditChainHead, "save", side_effect=RuntimeError("fixture audit rollback")):
            self.assertEqual(client.post(url, payload, **options).status_code, 500)
        self.assertEqual(Purchase.objects.count(), previous_count)
        self.assertEqual(IdempotencyRecord.objects.count(), previous_keys)
        self.assertEqual(NumberSequence.objects.count(), previous_numbers)
        self.assertEqual(client.post(url, payload, **options).status_code, 201)

    def test_draft_write_permissions_csrf_and_posted_boundary(self):
        client, user = self.session("draft-protection", "ACCOUNTANT")
        url = "/api/v1/purchases/drafts/"
        detail = f"{url}{self.purchase.pk}/"
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "protected-draft"}
        self.assertEqual(client.patch(f"{url}{self.posted.pk}/", {"description": "fixture"}, **options).status_code, 403)
        csrf_client = APIClient(enforce_csrf_checks=True)
        csrf_client.cookies = client.cookies
        self.assertEqual(csrf_client.post(url, self.purchase_input(), **options).status_code, 403)
        UserPermissionOverride.objects.create(
            user=user, permission=Permission.objects.get(key="purchases.document.edit_draft"), effect="DENY",
        )
        self.assertEqual(client.patch(detail, {"description": "denied"}, **options).status_code, 403)
        self.assertEqual(client.get(detail).status_code, 200)
        self.assertNotIn("edit_fields", client.get(detail).data)
        keeper, user = self.session("draft-keeper-write", "WAREHOUSE_KEEPER")
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code="ACCOUNTANT"))
        self.assertEqual(keeper.post(url, self.purchase_input(), **options).status_code, 403)
        self.assertEqual(keeper.post("/api/v1/sales/drafts/", self.sale_input(), **options).status_code, 403)
        self.assertEqual(keeper.patch(detail, {"description": "denied"}, **options).status_code, 403)

    def test_changing_purchase_currency_requires_a_fresh_rate_snapshot(self):
        client, _ = self.session("draft-rate", "ACCOUNTANT")
        Currency.objects.create(code="USD", name="US Dollar")
        route = f"/api/v1/purchases/drafts/{self.purchase.pk}/"
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "new-currency"}
        self.assertEqual(client.patch(route, {"currency": "USD"}, **options).status_code, 400)
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.currency.code, "AFN")
        valid = {"currency": "USD", "rate": "70.0123", "rate_date": "2026-01-14"}
        self.assertEqual(client.patch(route, valid, **options).status_code, 200)
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.currency.code, "USD")
        self.assertEqual(self.purchase.exchange_rate, Decimal("70.0123"))
        self.assertEqual(self.purchase.rate_date, date(2026, 1, 14))

    def test_purchase_and_sale_drafts_continue_numbering_when_year_changes_back(self):
        client, _ = self.session("draft-year-change", "ACCOUNTANT")
        for domain, model, date_field, payload, prefix in (
            ("purchases", Purchase, "purchase_date", self.purchase_input(), "PI"),
            ("sales", Sale, "sale_date", self.sale_input(), "SI"),
        ):
            results = []
            for attempt, day in enumerate(("2026-01-15", "2026-04-15", "2026-02-15")):
                response = client.post(
                    f"/api/v1/{domain}/drafts/", {**payload, date_field: day},
                    format="json", HTTP_IDEMPOTENCY_KEY=f"year-change-{attempt}",
                )
                self.assertEqual(response.status_code, 201, response.data)
                results.append(model.objects.get(pk=response.data["id"]).document_number)
            self.assertEqual(results, [f"{prefix}-1404-00001", f"{prefix}-1405-00001", f"{prefix}-1404-00002"])

    def test_sale_editor_reads_exact_line_inputs_and_keeps_retained_ids_on_retry(self):
        client, user = self.session("sale-draft-editor", "ACCOUNTANT")
        url = f"/api/v1/sales/drafts/{self.sale.pk}/"
        financial_before = tuple(model.objects.count() for model in (JournalEntry, StockMovement, PartyLedgerAttribution))
        editable = client.get(url).data["edit_fields"]
        original = editable["lines"][0]
        self.assertEqual(original["unit_price"], "12.3456")
        self.assertEqual(editable["customer"], self.customer.pk)
        data = {"lines": [
            dict(original, quantity=3, unit_price="17.1234", discount="0.37"),
            {"product": self.product.pk, "unit": self.unit.pk, "quantity": 1, "unit_price": "2.0000"},
        ]}
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "edit-sale-lines"}
        response = client.patch(url, data, **options)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(client.patch(url, data, **options).data, response.data)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.status, SaleStatus.DRAFT)
        self.assertEqual(self.sale.document_number, "SI-READ-DRAFT")
        self.assertEqual(self.sale.subtotal, Decimal("53.37"))
        self.assertEqual(self.sale.total, Decimal("53.00"))
        self.assertEqual(self.sale.lines.count(), 2)
        self.assertEqual(self.sale.lines.get(pk=original["id"]).unit_price, Decimal("17.1234"))
        self.assertEqual(AuditEvent.objects.filter(
            user=user, entity="Sale", entity_id=str(self.sale.pk), action="UPDATE",
        ).count(), 1)
        self.assertEqual(tuple(model.objects.count() for model in (JournalEntry, StockMovement, PartyLedgerAttribution)),
                         financial_before)
        self.assertTrue(verify_audit_chain()["valid"])

        current_lines = client.get(url).data["edit_fields"]["lines"]
        remove_options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "remove-sale-line"}
        self.assertEqual(client.patch(url, {"lines": current_lines[:1]}, **remove_options).status_code, 400)
        removal = {"lines": current_lines[:1], "removed_lines": [{"id": current_lines[1]["id"]}]}
        self.assertEqual(client.patch(url, removal, **remove_options).status_code, 200)
        self.assertEqual(self.sale.lines.get().pk, original["id"])

    def test_sale_draft_edits_reject_linked_lines_invalid_ids_and_missing_permissions(self):
        client, user = self.session("sale-draft-protection", "ACCOUNTANT")
        url = f"/api/v1/sales/drafts/{self.sale.pk}/"
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "ordinary-only"}
        original = client.get(url).data["edit_fields"]["lines"][0]
        for lines in ([dict(original, id=999999999)], [original, original], [{"id": original["id"]}]):
            result = client.patch(url, {"lines": lines}, **options)
            self.assertEqual(result.status_code, 400, result.data)
        allocated = create_sale(
            customer=self.customer, sale_date=date(2026, 1, 15), currency="AFN", channel="WHOLESALE",
            payment_mode="CREDIT", document_number="SI-ALLOCATED-DRAFT",
            lines=[{"product": self.product, "unit": self.unit, "warehouse": self.warehouse,
                    "quantity": 1, "unit_price": "10.0000"}],
        )
        linked_url = f"/api/v1/sales/drafts/{allocated.pk}/"
        self.assertNotIn("edit_fields", client.get(linked_url).data)
        self.assertEqual(client.patch(linked_url, {"channel": "RETAIL"}, **options).status_code, 400)
        self.assertEqual(client.patch(f"/api/v1/sales/drafts/{self.finalized.pk}/",
                                      {"channel": "RETAIL"}, **options).status_code, 403)
        UserPermissionOverride.objects.create(
            user=user, permission=Permission.objects.get(key="sales.document.edit_draft"), effect="DENY",
        )
        restricted = client.get(url)
        self.assertEqual(restricted.status_code, 200)
        self.assertNotIn("edit_fields", restricted.data)
        self.assertEqual(client.patch(url, {"channel": "RETAIL"}, **options).status_code, 403)

    def test_sale_edit_rolls_back_line_mutation_and_allows_retry_if_audit_fails(self):
        client, _ = self.session("sale-draft-rollback", "ACCOUNTANT")
        url = f"/api/v1/sales/drafts/{self.sale.pk}/"
        original = client.get(url).data["edit_fields"]["lines"][0]
        payload = {"lines": [dict(original, unit_price="17.1234")]}
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "recover-sale-edit"}
        with patch.object(AuditChainHead, "save", side_effect=RuntimeError("fixture audit rollback")):
            self.assertEqual(client.patch(url, payload, **options).status_code, 500)
        self.assertEqual(self.sale.lines.get().unit_price, Decimal("12.3456"))
        self.assertEqual(client.patch(url, payload, **options).status_code, 200)
        self.assertEqual(self.sale.lines.get().unit_price, Decimal("17.1234"))
