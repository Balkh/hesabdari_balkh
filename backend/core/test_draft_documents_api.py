"""Authorization and projection regressions for the purchase and sale draft reads."""
import hashlib
from base64 import b64decode
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounting.balances import account_balance
from accounting.coa import seed_chart_of_accounts
from accounting.models import Account, JournalEntry, PostedImmutabilityError
from accounting.services import post_journal
from categories.services import create_category
from core.evidence_files import MAX_EVIDENCE_BYTES
from core.models import IdempotencyRecord
from currencies.models import Currency
from customer_custody.models import CustomerCustodyEvent, CustomerOwnershipEntitlement
from documents.models import NumberSequence
from fiscal_periods.services import close_period, create_period, reopen_period
from goods_in_transit.models import GoodsInTransitLot, TransitReceipt
from goods_in_transit.services import TransitValidationError, create_transit_lot
from inventory.models import StockMovement
from inventory.services import InventoryValidationError, assign_warehouse_account, receive_stock
from inventory.stock import stock_for
from parties.services import create_party
from party_ledger.models import PartyLedgerAttribution
from party_ledger.services import attribute_journal_line
from products.services import create_product
from purchases.models import (
    Purchase, PurchaseApprovalRevocation, PurchaseCancellation, PurchaseCommercialApproval, PurchaseDeliveryMode, PurchaseEvidence,
    PurchaseEvidenceKind, PurchaseFinancialPosting, PurchaseLine, PurchaseReviewAssignment, PurchaseReviewReturn, PurchaseStatus,
)
from purchases.services import PurchaseValidationError, create_purchase, post_purchase
from sales.models import (
    PaymentMode, Sale, SaleApprovalRevocation, SaleCommercialApproval, SaleEvidence, SaleLine,
    SaleLineWarehouseAllocation, SaleReviewAssignment, SaleReviewReturn, SaleStatus, SalesChannel,
    WarehouseCheck, WarehouseCheckHandover,
)
from sales.returns_services import ReturnValidationError, create_sales_return
from sales.services import (
    SalesValidationError, cancel_warehouse_check, create_sale, finalize_sale, finalize_warehouse_check,
    prepare_warehouse_check,
)
from security.audit_chain import verify_audit_chain
from security.models import (
    AuditChainHead, AuditEvent, GMRoleSlot, Permission, Role, RolePermission,
    UserPermissionOverride, UserRoleAssignment, UserWarehouseScope,
)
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

    def gm_session(self, username):
        user = get_user_model().objects.create_user(username=username)
        slot = GMRoleSlot.objects.get(code="GM")
        slot.assignment = UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code="GM"))
        slot.save(update_fields=["assignment", "updated_at"])
        client = APIClient()
        client.force_login(user)
        return client, user, register_login_session(user, client.session.session_key)

    def reviewer_session(self, username, key="sales.document.review"):
        user = get_user_model().objects.create_user(username=username)
        client = APIClient()
        client.force_login(user)
        register_login_session(user, client.session.session_key)
        grant = UserPermissionOverride.objects.create(
            user=user, permission=Permission.objects.get(key=key), effect="ALLOW",
        )
        return client, user, grant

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
            ("purchases", self.purchase, self.posted, {"delivery_mode", "edit_fields", "reference_labels", "review_version"}),
            ("sales", self.sale, self.finalized,
             {"sale_type", "channel", "payment_mode", "edit_fields", "reference_labels", "review_version"}),
        ):
            with self.subTest(domain=domain):
                url = f"/api/v1/{domain}/drafts/"
                page = client.get(url, {"q": "read", "page_size": 1})
                self.assertEqual(page.status_code, 200, page.data)
                self.assertEqual(page.data, {
                    "count": 1, "page": 1, "page_size": 1,
                    "can_search_counterparty": True,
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

    def test_purchase_submission_freezes_the_current_terms_without_financial_effects(self):
        client, actor = self.session("purchase-submit", "ACCOUNTANT")
        keeper, keeper_user = self.session("purchase-submit-keeper", "WAREHOUSE_KEEPER")
        draft = f"/api/v1/purchases/drafts/{self.purchase.pk}/"
        queue = "/api/v1/purchases/submitted/"
        submit_permission = Permission.objects.get(key="purchases.document.submit")
        version = client.get(draft).data["review_version"]

        def submit(browser, token, key, route=draft):
            return browser.post(route + "submit/", {"version": token}, format="json", HTTP_IDEMPOTENCY_KEY=key)

        UserPermissionOverride.objects.create(user=keeper_user, permission=submit_permission, effect="ALLOW")
        self.assertEqual(submit(keeper, version, "purchase-keeper").status_code, 403)
        self.assertEqual(keeper.get(queue).status_code, 403)
        self.assertEqual(client.get(queue).data["count"], 0)
        Purchase.objects.filter(pk=self.purchase.pk).update(description="Current supplier terms")
        self.assertEqual(submit(client, version, "purchase-stale").status_code, 409)
        version = client.get(draft).data["review_version"]
        line = self.purchase.lines.get()
        PurchaseLine.objects.filter(pk=line.pk).update(line_total=Decimal("0.00"))
        self.assertEqual(submit(client, client.get(draft).data["review_version"], "purchase-totals").status_code, 400)
        PurchaseLine.objects.filter(pk=line.pk).update(line_total=line.line_total)

        other = f"/api/v1/purchases/drafts/{self.next_purchase.pk}/"
        Purchase.objects.filter(pk=self.next_purchase.pk).update(delivery_mode=PurchaseDeliveryMode.IN_TRANSIT)
        self.assertNotEqual(client.get(other).data["review_version"], version)
        self.assertEqual(submit(client, version, "purchase-transit", route=other).status_code, 409)

        with patch("purchases.review.record_audit_event", side_effect=RuntimeError("fixture purchase submission rollback")):
            self.assertEqual(submit(client, version, "purchase-submit").status_code, 500)
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.status, PurchaseStatus.DRAFT)
        counts = tuple(model.objects.count() for model in (JournalEntry, StockMovement, PartyLedgerAttribution))
        for key in ("purchase-submit", "purchase-submit", "purchase-repeat"):
            response = submit(client, version, key)
            self.assertEqual((response.status_code, response.data), (200, {"id": self.purchase.pk}))
        denied = UserPermissionOverride.objects.create(
            user=actor, permission=Permission.objects.get(key="purchases.document.view"), effect="DENY",
        )
        self.assertEqual(submit(client, version, "purchase-submit").status_code, 403)
        denied.delete()

        self.purchase.refresh_from_db()
        self.assertEqual((self.purchase.status, self.purchase.submitted_version, self.purchase.submitted_by),
                         (PurchaseStatus.SUBMITTED, version, actor))
        audit = AuditEvent.objects.get(entity="Purchase", entity_id=str(self.purchase.pk), reason="Submitted for review")
        self.assertEqual(audit.new_state["description"], "Current supplier terms")
        self.assertEqual(audit.previous_state["lines"], audit.new_state["lines"])
        self.assertEqual(client.get(queue, {"counterparty": self.supplier.name}).data["results"], [{
            "id": self.purchase.pk, "document_number": self.purchase.document_number,
            "document_date": self.purchase.purchase_date, "status": PurchaseStatus.SUBMITTED, "currency_code": "AFN",
            "submitted_at": self.purchase.submitted_at, "evidence_state": "PENDING_EVIDENCE",
        }])
        details = client.get(draft).data
        self.assertNotIn("edit_fields", details)
        self.assertEqual(details["review_fields"]["description"], "Current supplier terms")
        self.assertEqual(details["submission"]["version"], version)
        self.assertEqual(client.patch(draft, {"description": "Overwrite"}, format="json",
                                      HTTP_IDEMPOTENCY_KEY="purchase-locked").status_code, 403)
        with self.assertRaises(PostedImmutabilityError):
            self.purchase.lines.update(quantity=9)
        with self.assertRaises(PostedImmutabilityError):
            self.purchase.delete()
        with self.assertRaises(PurchaseValidationError):
            post_purchase(purchase=self.purchase, user=actor)
        self.assertEqual(tuple(model.objects.count() for model in (JournalEntry, StockMovement, PartyLedgerAttribution)), counts)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_purchase_invoice_is_version_bound_immutable_and_permission_checked(self):
        writer, author = self.session("purchase-invoice-writer", "ACCOUNTANT")
        reader, reader_user = self.session("purchase-invoice-reader", "ACCOUNTANT")
        keeper, keeper_user = self.session("purchase-invoice-keeper", "WAREHOUSE_KEEPER")
        unregistered, _ = self.session("purchase-invoice-inactive", "ACCOUNTANT", register=False)
        submit_permission = Permission.objects.get(key="purchases.document.submit")
        UserPermissionOverride.objects.create(user=reader_user, permission=submit_permission, effect="DENY")
        UserPermissionOverride.objects.create(user=keeper_user, permission=submit_permission, effect="ALLOW")
        draft = f"/api/v1/purchases/drafts/{self.purchase.pk}/"
        queue = "/api/v1/purchases/submitted/"
        invoices = f"{queue}{self.purchase.pk}/invoices/"
        version = writer.get(draft).data["review_version"]
        png = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+lIukAAAAASUVORK5CYII=")
        filename = "فاکتور تامین کننده.png"

        def attach(client, content=png, name=filename, target_version=version):
            return client.post(invoices, {
                "version": target_version, "file": SimpleUploadedFile(name, content),
            }, format="multipart")

        finance = (JournalEntry, StockMovement, PartyLedgerAttribution)
        before = tuple(model.objects.count() for model in finance)
        self.assertEqual(attach(writer).status_code, 409)
        submitted = writer.post(draft + "submit/", {"version": version}, format="json",
                                HTTP_IDEMPOTENCY_KEY="supplier-invoice-submit")
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(writer.get(draft).data["submission"]["evidence"],
                         {"version": version, "state": "PENDING_EVIDENCE", "files": []})
        for client in (reader, keeper, unregistered):
            self.assertEqual(attach(client).status_code, 403)
        writer.handler.enforce_csrf_checks = True
        self.assertEqual(attach(writer).status_code, 403)
        writer.handler.enforce_csrf_checks = False
        self.assertEqual(attach(writer, target_version="0" * 64).status_code, 409)
        self.assertEqual(attach(writer, content=b"invalid PNG").status_code, 400)
        self.assertEqual(attach(writer, name="supplier.html").status_code, 400)
        self.assertEqual(attach(writer, target_version=[version, version]).status_code, 400)
        self.assertEqual(attach(writer, content=b"x" * (MAX_EVIDENCE_BYTES + 9000)).status_code, 413)
        with patch("purchases.evidence.record_audit_event", side_effect=RuntimeError("fixture invoice audit rollback")):
            self.assertEqual(attach(writer).status_code, 500)
        self.assertFalse(PurchaseEvidence.objects.exists())

        uploaded = attach(writer)
        self.assertEqual(uploaded.status_code, 200, uploaded.data)
        invoice_id = uploaded.data["id"]
        with patch("purchases.evidence.MAX_EVIDENCE_FILES", 1):
            self.assertEqual(attach(writer, name="duplicate.png").data, {"id": invoice_id})
            pdf = b"%PDF-1.4\n1 0 obj\nendobj\n%%EOF\n"
            self.assertEqual(attach(writer, content=pdf, name="second.pdf").status_code, 400)
        item = PurchaseEvidence.objects.get(pk=invoice_id)
        self.assertEqual((item.version, item.filename, item.uploaded_by, item.sha256),
                         (version, filename, author, hashlib.sha256(png).hexdigest()))
        with self.assertRaises(PostedImmutabilityError):
            PurchaseEvidence.objects.filter(pk=invoice_id).update(filename="changed.png")
        with self.assertRaises(PostedImmutabilityError):
            item.delete()
        self.assertEqual(AuditEvent.objects.get(entity="PurchaseInvoice", action="CREATE").new_state,
                         {"purchase_id": self.purchase.pk, "version": version, "size_bytes": len(png), "sha256": item.sha256})
        self.assertEqual(writer.get(queue).data["results"][0]["evidence_state"], "INVOICE_ATTACHED")
        visible = writer.get(draft).data["submission"]
        self.assertTrue(visible["can_attach_evidence"])
        self.assertEqual(visible["evidence_state"], "INVOICE_ATTACHED")
        self.assertFalse(PurchaseEvidence.objects.filter(
            purchase=self.purchase, kind=PurchaseEvidenceKind.WAREHOUSE_RECEIPT,
        ).exists())
        self.assertEqual(visible["evidence"]["files"][0]["id"], invoice_id)
        limited = reader.get(draft).data["submission"]
        self.assertFalse(limited["can_attach_evidence"])
        self.assertEqual(limited["evidence"], {"version": version, "state": "INVOICE_ATTACHED", "files": []})

        download_path = f"{invoices}{invoice_id}/"
        next_draft = f"/api/v1/purchases/drafts/{self.next_purchase.pk}/"
        next_version = writer.get(next_draft).data["review_version"]
        self.assertEqual(writer.post(next_draft + "submit/", {"version": next_version}, format="json",
                                     HTTP_IDEMPOTENCY_KEY="supplier-invoice-other-submit").status_code, 200)
        other = f"{queue}{self.next_purchase.pk}/invoices/{invoice_id}/"
        for client, path in ((reader, download_path), (keeper, download_path), (writer, other)):
            self.assertEqual(client.get(path).status_code, 403)
        head = writer.head(download_path)
        self.assertEqual((head.status_code, head.content, head["Content-Length"]), (200, b"", str(len(png))))
        self.assertFalse(AuditEvent.objects.filter(entity="PurchaseInvoice", action="ACCESS_GRANTED").exists())
        download = writer.get(download_path)
        self.assertEqual((download.status_code, download.content), (200, png))
        self.assertIn("attachment; filename*=utf-8''", download["Content-Disposition"])
        self.assertEqual(download["Cache-Control"], "private, no-store")
        self.assertEqual(download["X-Content-Type-Options"], "nosniff")
        self.assertEqual(download["Content-Security-Policy"], "sandbox")
        self.assertEqual(AuditEvent.objects.get(entity="PurchaseInvoice", action="ACCESS_GRANTED").user, author)
        PurchaseEvidence._base_manager.filter(pk=invoice_id).update(content=b"x" * len(png))
        self.assertEqual(writer.get(download_path).status_code, 503)
        self.assertEqual(AuditEvent.objects.filter(entity="PurchaseInvoice", action="ACCESS_GRANTED").count(), 1)
        self.purchase.refresh_from_db()
        self.assertEqual((self.purchase.status, self.purchase.submitted_version), (PurchaseStatus.SUBMITTED, version))
        self.assertEqual(tuple(model.objects.count() for model in finance), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_purchase_warehouse_receipt_is_optional_and_cannot_satisfy_invoice_requirement(self):
        writer, actor = self.session("purchase-receipt-writer", "ACCOUNTANT")
        reader, reader_user = self.session("purchase-receipt-reader", "ACCOUNTANT")
        submit_permission = Permission.objects.get(key="purchases.document.submit")
        UserPermissionOverride.objects.create(user=reader_user, permission=submit_permission, effect="DENY")
        draft = f"/api/v1/purchases/drafts/{self.purchase.pk}/"
        queue = "/api/v1/purchases/submitted/"
        receipts = f"{queue}{self.purchase.pk}/receipts/"
        invoices = f"{queue}{self.purchase.pk}/invoices/"
        version = writer.get(draft).data["review_version"]
        receipt_bytes = b"%PDF-1.4\n1 0 obj\n(Receipt)\nendobj\n%%EOF\n"
        invoice_bytes = b"%PDF-1.4\n1 0 obj\n(Invoice)\nendobj\n%%EOF\n"

        def attach(client, url, name="receipt.pdf", content=receipt_bytes, token=version):
            return client.post(url, {"version": token, "file": SimpleUploadedFile(name, content)}, format="multipart")

        finance = (JournalEntry, StockMovement, PartyLedgerAttribution)
        before = tuple(model.objects.count() for model in finance)
        self.assertEqual(writer.post(draft + "submit/", {"version": version}, format="json",
                                     HTTP_IDEMPOTENCY_KEY="warehouse-receipt-submit").status_code, 200)
        self.assertEqual(attach(reader, receipts).status_code, 403)
        self.assertEqual(attach(writer, receipts, token="0" * 64).status_code, 409)
        with patch("purchases.evidence.MAX_EVIDENCE_FILES", 2):
            receipt = attach(writer, receipts)
            self.assertEqual(receipt.status_code, 200)
            receipt_id = receipt.data["id"]
            self.assertEqual(attach(writer, receipts, "copy.pdf").data, {"id": receipt_id})
            self.assertEqual(attach(writer, receipts, "another.pdf", invoice_bytes).status_code, 400)
            detail = writer.get(draft).data["submission"]["evidence"]
            self.assertEqual(detail["state"], "PENDING_EVIDENCE")
            self.assertEqual([(file["kind"], file["id"]) for file in detail["files"]],
                             [(PurchaseEvidenceKind.WAREHOUSE_RECEIPT, receipt_id)])
            self.assertEqual(writer.get(queue).data["results"][0]["evidence_state"], "PENDING_EVIDENCE")
            self.assertEqual(reader.get(draft).data["submission"]["evidence"]["state"], "PENDING_EVIDENCE")
            invoice = attach(writer, invoices, "invoice.pdf", invoice_bytes)
            self.assertEqual(invoice.status_code, 200)
        invoice_id = invoice.data["id"]
        self.assertEqual(writer.get(queue).data["results"][0]["evidence_state"], "INVOICE_ATTACHED")
        self.assertEqual(writer.get(draft).data["submission"]["evidence"]["state"], "INVOICE_ATTACHED")
        self.assertEqual(writer.get(f"{invoices}{receipt_id}/").status_code, 403)
        self.assertEqual(writer.get(f"{receipts}{invoice_id}/").status_code, 403)
        self.assertEqual(reader.get(f"{receipts}{receipt_id}/").status_code, 403)
        response = writer.get(f"{receipts}{receipt_id}/")
        self.assertEqual((response.status_code, response.content), (200, receipt_bytes))
        self.assertEqual(AuditEvent.objects.filter(entity="PurchaseWarehouseReceipt", user=actor,
                                                   entity_id=str(receipt_id)).count(), 2)
        self.purchase.refresh_from_db()
        self.assertEqual((self.purchase.status, self.purchase.submitted_version), (PurchaseStatus.SUBMITTED, version))
        self.assertEqual(tuple(model.objects.count() for model in finance), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_purchase_review_assignment_requires_gm_mfa_and_restricts_versions_and_evidence(self):
        writer, writer_user = self.session("purchase-assign-writer", "ACCOUNTANT")
        gm, manager, gm_session = self.gm_session("purchase-assign-gm")
        key = "purchases.document.review"
        reviewer, reviewer_user, _ = self.reviewer_session("purchase-reviewer", key)
        alternate, alternate_user, alternate_grant = self.reviewer_session("purchase-reviewer-alternate", key)
        keeper, keeper_user = self.session("purchase-assign-keeper", "WAREHOUSE_KEEPER")
        UserPermissionOverride.objects.create(
            user=keeper_user, permission=Permission.objects.get(key=key), effect="ALLOW",
        )
        draft = f"/api/v1/purchases/drafts/{self.purchase.pk}/"
        submitted = f"/api/v1/purchases/submitted/{self.purchase.pk}/"
        queue = "/api/v1/purchases/reviews/"
        assigned = f"{queue}{self.purchase.pk}/"
        version = writer.get(draft).data["review_version"]
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "purchase-review-submit"}
        self.assertEqual(writer.post(draft + "submit/", {"version": version}, **options).status_code, 200)
        ledger_models = (JournalEntry, StockMovement, PartyLedgerAttribution)
        before = tuple(model.objects.count() for model in ledger_models)
        invoice_content = b"%PDF-1.4\n1 0 obj\n(Invoice fixture)\nendobj\n%%EOF\n"
        receipt_content = b"%PDF-1.4\n1 0 obj\n(Receipt fixture)\nendobj\n%%EOF\n"
        for path, filename, content in (("invoices/", "invoice.pdf", invoice_content),
                                        ("receipts/", "receipt.pdf", receipt_content)):
            upload = writer.post(submitted + path, {
                "version": version, "file": SimpleUploadedFile(filename, content),
            }, format="multipart")
            self.assertEqual(upload.status_code, 200, upload.data)
        evidence = {item.kind: item.pk for item in PurchaseEvidence.objects.filter(purchase=self.purchase)}
        invoice = f"invoices/{evidence[PurchaseEvidenceKind.INVOICE]}/"
        receipt = f"receipts/{evidence[PurchaseEvidenceKind.WAREHOUSE_RECEIPT]}/"

        payload = {"version": version, "reviewer_username": reviewer_user.username,
                   "previous_assignment_id": None, "reason": "Verify supplier terms"}

        def assign(client, request_key, **changes):
            return client.post(submitted + "assign-review/", {**payload, **changes},
                               format="json", HTTP_IDEMPOTENCY_KEY=request_key)

        self.assertEqual(assign(writer, "deny-writer").status_code, 403)
        self.assertEqual(assign(gm, "deny-mfa").status_code, 403)
        self.assertEqual(keeper.get(queue).status_code, 403)
        self.assertEqual(reviewer.get(queue).data["count"], 0)
        self.assertEqual(reviewer.get(assigned).status_code, 403)
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        self.assertEqual(gm.get(draft).data["submission"]["assign_review"], {"current": None})
        self.assertNotIn("assign_review", writer.get(draft).data["submission"])
        for candidate in (writer_user, keeper_user):
            self.assertEqual(assign(gm, "deny-" + candidate.username, reviewer_username=candidate.username).status_code, 400)
        self.assertEqual(assign(gm, "stale-version", version="0" * 64).status_code, 409)
        with patch("purchases.review.record_audit_event", side_effect=RuntimeError("fixture assignment audit rollback")):
            self.assertEqual(assign(gm, "assign-first").status_code, 500)
        self.assertFalse(PurchaseReviewAssignment.objects.exists())
        response = assign(gm, "assign-first")
        self.assertEqual(response.status_code, 200, response.data)
        first = PurchaseReviewAssignment.objects.get(pk=response.data["id"])
        self.assertEqual((first.version, first.assigned_by, first.reviewer, first.reason),
                         (version, manager, reviewer_user, payload["reason"]))
        self.assertEqual(assign(gm, "assign-first").data, response.data)
        self.assertEqual(assign(gm, "wrong-precondition", reviewer_username=alternate_user.username).status_code, 409)
        self.assertEqual(gm.get(draft).data["submission"]["assign_review"]["current"]["id"], first.pk)
        with self.assertRaises(PostedImmutabilityError):
            first.delete()
        self.assertEqual(reviewer.get(queue).data["count"], 1)
        detail = reviewer.get(assigned)
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["submission"]["assignment"]["id"], first.pk)
        self.assertEqual(detail.data["review_fields"]["supplier"], self.supplier.pk)
        self.assertEqual(detail.data["reference_labels"][f"supplier:{self.supplier.pk}"]["name"], self.supplier.name)
        self.assertFalse(detail.data["submission"]["can_attach_evidence"])
        self.assertNotIn("assign_review", detail.data["submission"])
        self.assertNotIn("edit_fields", detail.data)
        self.assertEqual(reviewer.get(draft).status_code, 403)
        self.assertEqual(reviewer.get(submitted + invoice).status_code, 403)
        self.assertEqual(alternate.get(assigned + invoice).status_code, 403)
        self.assertEqual(reviewer.get(f"{queue}{self.next_purchase.pk}/" + invoice).status_code, 403)
        self.assertEqual(reviewer.get(assigned + invoice).content, invoice_content)
        self.assertEqual(reviewer.get(assigned + receipt).content, receipt_content)
        self.assertEqual(AuditEvent.objects.filter(user=reviewer_user, action="ACCESS_GRANTED",
                                                   entity__in=("PurchaseInvoice", "PurchaseWarehouseReceipt")).count(), 2)

        changed = assign(gm, "replace", reviewer_username=alternate_user.username, previous_assignment_id=first.pk)
        self.assertEqual(changed.status_code, 200, changed.data)
        self.assertEqual(PurchaseReviewAssignment.objects.filter(purchase=self.purchase).count(), 2)
        change_audit = AuditEvent.objects.get(entity="PurchaseReviewAssignment", entity_id=str(changed.data["id"]))
        self.assertEqual(change_audit.previous_state, {"assignment_id": first.pk, "reviewer_id": reviewer_user.pk})
        self.assertEqual(reviewer.get(queue).data["count"], 0)
        for path in (assigned, assigned + invoice, assigned + receipt):
            self.assertEqual(reviewer.get(path).status_code, 403)
        self.assertTrue(AuditEvent.objects.filter(
            user=reviewer_user, action="PERMISSION_DENIED", entity_id="purchases.document.review.assigned_detail",
            reason="PURCHASE_REVIEW_ASSIGNMENT_REQUIRED",
        ).exists())
        self.assertEqual(alternate.get(assigned).status_code, 200)
        alternate_grant.delete()
        self.assertEqual(alternate.get(assigned).status_code, 403)
        self.purchase.refresh_from_db()
        self.assertEqual((self.purchase.status, self.purchase.submitted_version), (PurchaseStatus.SUBMITTED, version))
        self.assertEqual(tuple(model.objects.count() for model in ledger_models), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_purchase_review_return_preserves_terms_and_requires_a_new_version_and_evidence(self):
        writer, author = self.session("purchase-correction-writer", "ACCOUNTANT")
        gm, _, gm_session = self.gm_session("purchase-correction-gm")
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        reviewer, reviewer_user, _ = self.reviewer_session("purchase-correction-reviewer", "purchases.document.review")
        outsider, _, _ = self.reviewer_session("purchase-correction-outsider", "purchases.document.review")
        draft = f"/api/v1/purchases/drafts/{self.purchase.pk}/"
        submitted = f"/api/v1/purchases/submitted/{self.purchase.pk}/"
        assigned = f"/api/v1/purchases/reviews/{self.purchase.pk}/"

        def mutate(client, method, url, payload, key):
            return getattr(client, method)(url, payload, format="json", HTTP_IDEMPOTENCY_KEY=key)

        version = writer.get(draft).data["review_version"]
        self.assertEqual(mutate(writer, "post", draft + "submit/", {"version": version}, "initial-review").status_code, 200)
        content = b"%PDF-1.4\n1 0 obj\n(Original invoice)\nendobj\n%%EOF\n"
        uploaded = writer.post(submitted + "invoices/", {"version": version, "file": SimpleUploadedFile("original.pdf", content)},
                               format="multipart")
        self.assertEqual(uploaded.status_code, 200, uploaded.data)
        invoice = f"invoices/{uploaded.data['id']}/"
        assign = {"version": version, "reviewer_username": reviewer_user.username, "previous_assignment_id": None,
                  "reason": "Check original supplier terms"}
        assignment = mutate(gm, "post", submitted + "assign-review/", assign, "first-assignment")
        self.assertEqual(assignment.status_code, 200, assignment.data)
        payload = {"version": version, "assignment_id": assignment.data["id"], "reason": "Correct the goods quantity"}
        finance = (JournalEntry, StockMovement, PartyLedgerAttribution)
        before = tuple(model.objects.count() for model in finance)

        self.assertEqual(mutate(outsider, "post", assigned + "return/", payload, "outsider-return").status_code, 403)
        self.assertEqual(mutate(reviewer, "post", assigned + "return/", {**payload, "reason": " "}, "blank").status_code, 400)
        self.assertEqual(mutate(reviewer, "post", assigned + "return/", {**payload, "version": "0" * 64}, "stale").status_code, 409)
        with patch("purchases.review.record_audit_event", side_effect=RuntimeError("fixture return rollback")):
            self.assertEqual(mutate(reviewer, "post", assigned + "return/", payload, "return-purchase").status_code, 500)
        self.assertFalse(PurchaseReviewReturn.objects.exists())
        self.assertEqual(reviewer.get(assigned).status_code, 200)
        for _ in range(2):
            self.assertEqual(mutate(reviewer, "post", assigned + "return/", payload, "return-purchase").status_code, 200)
        returned = PurchaseReviewReturn.objects.get()
        self.assertEqual((returned.assignment.version, returned.submitted_by, returned.reason),
                         (version, author, payload["reason"]))
        self.assertEqual(returned.submitted_snapshot["status"], PurchaseStatus.SUBMITTED)
        with self.assertRaises(PostedImmutabilityError):
            returned.delete()
        self.assertEqual(reviewer.get(assigned + invoice).status_code, 403)
        self.assertEqual(reviewer.get("/api/v1/purchases/reviews/").data["count"], 0)
        current = writer.get(draft).data
        self.assertEqual(current["status"], PurchaseStatus.RETURNED)
        self.assertEqual(current["returned_review"]["evidence"]["files"][0]["id"], uploaded.data["id"])
        self.assertEqual(writer.get(submitted + invoice).content, content)
        self.assertEqual(writer.get("/api/v1/purchases/drafts/", {"q": self.purchase.document_number}).data["results"][0]["status"],
                         PurchaseStatus.RETURNED)
        self.purchase.refresh_from_db()
        with self.assertRaises(PurchaseValidationError):
            post_purchase(purchase=self.purchase, user=author)

        change = {"description": "Corrected supplier terms"}
        self.assertEqual(mutate(writer, "patch", draft, change, "missing-correction-token").status_code, 400)
        self.assertEqual(mutate(writer, "patch", draft, {**change, "correction_version": "0" * 64}, "stale-correction").status_code, 400)
        self.assertEqual(mutate(writer, "patch", draft, {**change, "correction_version": version}, "save-correction").status_code, 200)
        revised = writer.get(draft).data["review_version"]
        self.assertNotIn(revised, (version, current["review_version"]))
        self.assertEqual(mutate(writer, "post", draft + "submit/", {"version": current["review_version"]}, "old-submit").status_code, 409)
        self.assertEqual(mutate(writer, "post", draft + "submit/", {"version": revised}, "submit-correction").status_code, 200)
        latest = writer.get(draft).data
        self.assertEqual(latest["review_fields"]["description"], change["description"])
        self.assertEqual(latest["submission"]["evidence"], {"version": revised, "state": "PENDING_EVIDENCE", "files": []})
        self.assertEqual(latest["returned_review"]["version"], version)
        self.assertEqual(PurchaseReviewReturn.objects.get().submitted_snapshot, returned.submitted_snapshot)
        self.assertEqual(reviewer.get(assigned).status_code, 403)
        self.assertEqual(writer.get(submitted + invoice).content, content)
        self.assertEqual(mutate(gm, "post", submitted + "assign-review/", {**assign, "version": revised}, "new-assignment").status_code, 200)
        self.assertEqual(reviewer.get(assigned).data["submission"]["evidence"]["files"], [])
        self.assertEqual(reviewer.get(assigned + invoice).status_code, 403)
        self.assertEqual(tuple(model.objects.count() for model in finance), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_purchase_commercial_approval_binds_supplier_invoice_and_can_be_revoked_before_posting(self):
        writer, author = self.session("purchase-approval-writer", "ACCOUNTANT")
        gm, manager, gm_session = self.gm_session("purchase-approval-gm")
        grant = Permission.objects.get(key="purchases.document.approve")
        UserPermissionOverride.objects.create(user=author, permission=grant, effect="ALLOW")
        draft = f"/api/v1/purchases/drafts/{self.purchase.pk}/"
        submitted = f"/api/v1/purchases/submitted/{self.purchase.pk}/"
        approved_queue = "/api/v1/purchases/approved/"
        revoke = f"{approved_queue}{self.purchase.pk}/revoke/"

        def send(client, url, payload, token):
            return client.post(url, payload, format="json", HTTP_IDEMPOTENCY_KEY=token)

        version = writer.get(draft).data["review_version"]
        self.assertEqual(send(writer, draft + "submit/", {"version": version}, "approval-submit").status_code, 200)
        receipt_bytes = b"%PDF-1.4\n1 0 obj\n(Receipt only)\nendobj\n%%EOF\n"
        invoice_bytes = b"%PDF-1.4\n1 0 obj\n(Supplier invoice)\nendobj\n%%EOF\n"

        def attach(path, name, file_bytes):
            response = writer.post(submitted + path, {
                "version": version, "file": SimpleUploadedFile(name, file_bytes),
            }, format="multipart")
            self.assertEqual(response.status_code, 200, response.data)
            return response.data["id"]

        payload = {"version": version, "invoice_id": attach("receipts/", "receipt.pdf", receipt_bytes),
                   "invoice_check": "MATCHED"}
        approval_path = submitted + "approve/"
        self.assertEqual(send(writer, approval_path, payload, "deny-employee").status_code, 403)
        self.assertEqual(send(gm, approval_path, payload, "deny-unverified").status_code, 403)
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        self.assertTrue(gm.get(draft).data["submission"]["can_approve"])
        self.assertEqual(send(gm, approval_path, payload, "receipt-required-invoice").status_code, 400)
        invoice_id = attach("invoices/", "supplier-invoice.pdf", invoice_bytes)
        payload["invoice_id"] = invoice_id
        self.assertEqual(send(gm, approval_path, {**payload, "invoice_check": "UNCHECKED"}, "unchecked").status_code, 400)
        self.assertEqual(send(gm, approval_path, {**payload, "version": "0" * 64}, "obsolete").status_code, 409)
        PurchaseEvidence._base_manager.filter(pk=invoice_id).update(content=b"x" * len(invoice_bytes))
        self.assertEqual(send(gm, approval_path, payload, "corrupt-invoice").status_code, 503)
        PurchaseEvidence._base_manager.filter(pk=invoice_id).update(content=invoice_bytes)
        with patch("purchases.approval.record_audit_event", side_effect=RuntimeError("fixture approval rollback")):
            self.assertEqual(send(gm, approval_path, payload, "approve-version").status_code, 500)
        self.assertFalse(PurchaseCommercialApproval.objects.exists())
        self.assertEqual(writer.get(draft).data["status"], "SUBMITTED")
        ledger_models = (JournalEntry, StockMovement, PartyLedgerAttribution)
        before = tuple(model.objects.count() for model in ledger_models)
        for _ in range(2):
            self.assertEqual(send(gm, approval_path, payload, "approve-version").status_code, 200)
        approval = PurchaseCommercialApproval.objects.get()
        self.assertEqual((approval.purchase_id, approval.approved_by, approval.invoice_id, approval.version),
                         (self.purchase.pk, manager, invoice_id, version))
        self.assertEqual(approval.submitted_snapshot["status"], PurchaseStatus.SUBMITTED)
        self.assertEqual(approval.submitted_snapshot["submitted_version"], version)
        self.assertEqual(AuditEvent.objects.get(entity="PurchaseCommercialApproval").new_state["invoice_sha256"],
                         hashlib.sha256(invoice_bytes).hexdigest())
        with self.assertRaises(PostedImmutabilityError):
            approval.delete()
        self.assertEqual(send(gm, approval_path, payload, "double-approve").status_code, 409)
        self.assertEqual(gm.get(approved_queue).data["results"][0]["status"], PurchaseStatus.APPROVED)
        self.assertEqual(writer.get("/api/v1/purchases/submitted/").data["count"], 0)
        details = gm.get(draft).data
        self.assertEqual(details["submission"]["approval"]["invoice_id"], invoice_id)
        self.assertTrue(details["submission"]["can_revoke_approval"])
        self.assertFalse(details["submission"]["can_attach_evidence"])
        self.assertNotIn("edit_fields", details)
        self.assertEqual(writer.get(f"{submitted}invoices/{invoice_id}/").content, invoice_bytes)
        self.purchase.refresh_from_db()
        with self.assertRaises(PurchaseValidationError):
            post_purchase(purchase=self.purchase, user=author)

        revocation_payload = {"version": version, "approval_id": approval.pk, "reason": "Verify the freight terms"}
        self.assertEqual(send(writer, revoke, revocation_payload, "deny-employee-revoke").status_code, 403)
        self.assertEqual(send(gm, revoke, {**revocation_payload, "approval_id": approval.pk + 1}, "stale-revoke").status_code, 409)
        self.assertEqual(send(gm, revoke, revocation_payload, "revoke-approved-purchase").status_code, 200)
        revocation = PurchaseApprovalRevocation.objects.get(approval=approval)
        self.assertEqual((revocation.revoked_by, revocation.reason), (manager, revocation_payload["reason"]))
        returned = writer.get(draft).data
        self.assertEqual(returned["status"], PurchaseStatus.RETURNED)
        self.assertTrue(returned["returned_review"]["approval_revoked"])
        self.assertEqual(returned["returned_review"]["reason"], revocation.reason)
        self.assertEqual(send(writer, draft + "submit/", {"version": returned["review_version"]},
                              "resubmit-revoked-purchase").status_code, 200)
        new = writer.get(draft).data
        self.assertEqual(new["submission"]["evidence"]["state"], "PENDING_EVIDENCE")
        self.assertEqual(send(gm, approval_path, {**payload, "version": new["submission"]["version"]},
                              "prior-version-invoice").status_code, 400)
        self.assertEqual(writer.get(f"{submitted}invoices/{invoice_id}/").content, invoice_bytes)
        self.assertEqual(writer.get(approved_queue).data["count"], 0)
        self.assertEqual(tuple(model.objects.count() for model in ledger_models), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_purchase_financial_posting_is_versioned_authorized_atomic_and_traceable(self):
        accountant, author = self.session("purchase-post-accountant", "ACCOUNTANT")
        keeper, keeper_user = self.session("purchase-post-keeper", "WAREHOUSE_KEEPER")
        gm, manager, gm_session = self.gm_session("purchase-post-gm")
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        post_key = "purchases.document.post"
        poster, poster_user, _ = self.reviewer_session("purchase-post-only", post_key)
        view_key = Permission.objects.get(key="purchases.document.view")
        for user in (keeper_user, poster_user):
            UserPermissionOverride.objects.create(user=user, permission=view_key, effect="ALLOW")
        UserPermissionOverride.objects.create(user=keeper_user, permission=Permission.objects.get(key=post_key), effect="ALLOW")
        draft = f"/api/v1/purchases/drafts/{self.purchase.pk}/"
        submitted = f"/api/v1/purchases/submitted/{self.purchase.pk}/"
        approved = f"/api/v1/purchases/approved/{self.purchase.pk}/"
        version = accountant.get(draft).data["review_version"]
        payload = {"version": version, "approval_id": 1}

        def send(client, url, body, key):
            return client.post(url, body, format="json", HTTP_IDEMPOTENCY_KEY=key)

        self.assertEqual(send(accountant, approved + "post/", payload, "draft-post").status_code, 409)
        self.assertEqual(send(accountant, draft + "submit/", {"version": version}, "posting-submit").status_code, 200)
        self.assertEqual(send(accountant, approved + "post/", payload, "submitted-post").status_code, 409)
        invoice_bytes = b"%PDF-1.4\n1 0 obj\n(Approved supplier invoice)\nendobj\n%%EOF\n"
        invoice = accountant.post(submitted + "invoices/", {
            "version": version, "file": SimpleUploadedFile("invoice.pdf", invoice_bytes),
        }, format="multipart")
        self.assertEqual(invoice.status_code, 200, invoice.data)
        invoice_id = invoice.data["id"]
        result = send(gm, submitted + "approve/", {
            "version": version, "invoice_id": invoice_id, "invoice_check": "MATCHED",
        }, "approve-for-posting")
        self.assertEqual(result.status_code, 200, result.data)
        approval = PurchaseCommercialApproval.objects.get()
        payload["approval_id"] = approval.pk
        self.assertTrue(poster.get(draft).data["submission"]["can_post"])
        self.assertEqual(poster.get(f"{submitted}invoices/{invoice_id}/").content, invoice_bytes)
        self.assertEqual(send(keeper, approved + "post/", payload, "keeper-post").status_code, 403)
        self.assertEqual(keeper.get("/api/v1/purchases/posted/").status_code, 403)
        self.assertEqual(send(poster, approved + "post/", {**payload, "approval_id": approval.pk + 1},
                              "old-approval").status_code, 409)
        self.assertEqual(send(poster, approved + "post/", {**payload, "version": "0" * 64},
                              "old-version").status_code, 409)
        missing_period = send(accountant, approved + "post/", payload, "financial-post")
        self.assertEqual((missing_period.status_code, missing_period.data["error"]["code"]), (409, "purchase_post_period"))
        day = self.purchase.purchase_date
        period = create_period(name="Purchase posting", start_date=day, end_date=day)
        close_period(period, user=manager, reason="Verify the period guard")
        closed_period = send(accountant, approved + "post/", payload, "financial-post")
        self.assertEqual(closed_period.status_code, 409)
        reopen_period(period, user=manager, reason="Post the purchase fixture")
        seed_chart_of_accounts()
        unmapped = send(accountant, approved + "post/", payload, "financial-post")
        self.assertEqual((unmapped.status_code, unmapped.data["error"]["code"]), (409, "purchase_post_setup"))
        assign_warehouse_account(warehouse=self.warehouse, account=Account.objects.get(code="1410"))
        PurchaseEvidence._base_manager.filter(pk=invoice_id).update(content=b"x" * len(invoice_bytes))
        corrupt = send(accountant, approved + "post/", payload, "financial-post")
        self.assertEqual((corrupt.status_code, corrupt.data["error"]["code"]), (503, "purchase_post_invoice"))
        PurchaseEvidence._base_manager.filter(pk=invoice_id).update(content=invoice_bytes)
        with patch("purchases.services.receive_stock", side_effect=InventoryValidationError("fixture receipt rollback")):
            self.assertEqual(send(accountant, approved + "post/", payload, "financial-post").status_code, 409)
        for model in (JournalEntry, StockMovement, PartyLedgerAttribution, PurchaseFinancialPosting):
            self.assertFalse(model.objects.exists(), model)
        self.assertEqual(accountant.get(draft).data["status"], PurchaseStatus.APPROVED)
        for _ in range(2):
            posted = send(accountant, approved + "post/", payload, "financial-post")
            self.assertEqual(posted.status_code, 200, posted.data)
        self.assertEqual(send(accountant, approved + "post/", payload, "second-post").status_code, 409)
        self.assertEqual(send(gm, approved + "revoke/", {**payload, "reason": "Already posted"},
                              "post-revoke").status_code, 409)
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.status, PurchaseStatus.POSTED)
        posting = PurchaseFinancialPosting.objects.get(approval=approval)
        journal = JournalEntry.objects.get()
        self.assertEqual((posting.journal_entry, posting.posted_by), (journal, author))
        self.assertEqual(journal.source_id, self.purchase.document_number)
        self.assertEqual(journal.lines.get(account__code="1410").debit, Decimal("24.69"))
        payable = journal.lines.get(account__code="2110")
        self.assertEqual(payable.credit, Decimal("24.69"))
        self.assertEqual(PartyLedgerAttribution.objects.get().party, self.supplier)
        self.assertEqual(StockMovement.objects.get().reference, f"{self.purchase.document_number}:LINE:{self.purchase.lines.get().pk}")
        self.assertEqual(stock_for(self.product, self.warehouse), 2)
        self.assertEqual(accountant.get("/api/v1/purchases/approved/").data["count"], 0)
        posted_row, = accountant.get("/api/v1/purchases/posted/").data["results"]
        self.assertEqual((posted_row["id"], posted_row["status"]), (self.purchase.pk, PurchaseStatus.POSTED))
        self.assertEqual(accountant.get(f"/api/v1/purchases/drafts/{self.posted.pk}/").status_code, 403)
        detail = accountant.get(draft).data
        self.assertNotIn("edit_fields", detail)
        self.assertNotIn("can_post", detail["submission"])
        self.assertEqual(detail["submission"]["posting"]["journal_number"], journal.number)
        self.assertNotIn("journal_number", poster.get(draft).data["submission"]["posting"])
        self.assertEqual(poster.get(f"{submitted}invoices/{invoice_id}/").content, invoice_bytes)
        with self.assertRaises(PostedImmutabilityError):
            posting.delete()
        audit = AuditEvent.objects.get(entity="Purchase", action="POST")
        self.assertEqual((audit.new_state["approval_id"], audit.new_state["invoice_id"], audit.new_state["submitted_version"]),
                         (approval.pk, invoice_id, version))
        self.assertTrue(verify_audit_chain()["valid"])

    def test_transit_purchase_and_physical_receipts_use_separate_authorized_postings(self):
        accountant, actor = self.session("transit-accountant", "ACCOUNTANT")
        keeper, keeper_user = self.session("transit-receiver", "WAREHOUSE_KEEPER")
        gm, manager, gm_session = self.gm_session("transit-purchase-gm")
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        other = create_product(code="TRANSIT-SECOND", name="Second item", name_fa="کالای دوم",
                               category=self.product.category, primary_uom=self.unit)
        input_data = {**self.purchase_input(), "delivery_mode": "IN_TRANSIT", "lines": [
            {"product": self.product.pk, "quantity": 5, "unit_price": "8.00"},
            {"product": other.pk, "quantity": 3, "unit_price": "7.00"},
        ]}

        def submit(client, url, body, key):
            return client.post(url, body, format="json", HTTP_IDEMPOTENCY_KEY=key)

        created = submit(accountant, "/api/v1/purchases/drafts/", input_data, "transit-draft")
        self.assertEqual(created.status_code, 201, created.data)
        purchase = Purchase.objects.get(pk=created.data["id"])
        # Existing valid document numbers can fill the entire field.
        Purchase.objects.filter(pk=purchase.pk).update(document_number="PI-" + "T" * 27)
        draft = f"/api/v1/purchases/drafts/{purchase.pk}/"
        submitted = f"/api/v1/purchases/submitted/{purchase.pk}/"
        posting_url = f"/api/v1/purchases/approved/{purchase.pk}/post/"
        version = accountant.get(draft).data["review_version"]
        self.assertEqual(submit(accountant, draft + "submit/", {"version": version}, "transit-submit").status_code, 200)
        self.assertEqual(submit(gm, submitted + "approve/", {
            "version": version, "invoice_id": 1, "invoice_check": "MATCHED",
        }, "transit-no-invoice").status_code, 400)
        invoice_bytes = b"%PDF-1.4\n1 0 obj\n(Approved Transit invoice)\nendobj\n%%EOF\n"
        invoice = accountant.post(submitted + "invoices/", {
            "version": version, "file": SimpleUploadedFile("transit.pdf", invoice_bytes),
        }, format="multipart")
        self.assertEqual(invoice.status_code, 200, invoice.data)
        self.assertEqual(submit(gm, submitted + "approve/", {
            "version": version, "invoice_id": invoice.data["id"], "invoice_check": "MATCHED",
        }, "transit-approve").status_code, 200)
        self.assertFalse(JournalEntry.objects.exists())
        self.assertFalse(GoodsInTransitLot.objects.exists())

        seed_chart_of_accounts()
        period = create_period(name="Transit purchase and arrival", start_date=date(2026, 1, 14), end_date=date(2026, 1, 16))
        approval = PurchaseCommercialApproval.objects.get(purchase=purchase)
        posting = {"version": version, "approval_id": approval.pk}

        def reject_second_lot(**kwargs):
            if kwargs["purchase_line"].product_id == other.pk:
                raise TransitValidationError("Second line failed")
            return create_transit_lot(**kwargs)

        with patch("goods_in_transit.services.create_transit_lot", side_effect=reject_second_lot):
            self.assertEqual(submit(accountant, posting_url, posting, "transit-post").status_code, 409)
        self.assertFalse(JournalEntry.objects.exists())
        self.assertFalse(GoodsInTransitLot.objects.exists())
        for _ in range(2):
            posted = submit(accountant, posting_url, posting, "transit-post")
            self.assertEqual(posted.status_code, 200, posted.data)
        journal = PurchaseFinancialPosting.objects.get(approval=approval).journal_entry
        self.assertEqual(journal.lines.get(account__code="1430").debit, Decimal("61.00"))
        self.assertEqual(journal.lines.get(account__code="2110").credit, Decimal("61.00"))
        self.assertEqual(set(journal.goods_in_transit_lots.values_list("product_id", "original_quantity")),
                         {(self.product.pk, 5), (other.pk, 3)})
        self.assertFalse(StockMovement.objects.exists())
        self.assertEqual(len(accountant.get(draft).data["review_fields"]["lines"]), 2)

        lot = journal.goods_in_transit_lots.get(product=self.product)
        receipts = f"/api/v1/warehouses/{self.warehouse.pk}/transit/{lot.pk}/receipts/"
        receipt_input = {"quantity": 2, "receipt_date": "2026-01-16"}
        self.assertEqual(submit(keeper, receipts, receipt_input, "transit-receipt").status_code, 403)
        scope = UserWarehouseScope.objects.create(user=keeper_user, warehouse=self.warehouse)
        self.assertEqual(submit(keeper, receipts, {**receipt_input, "quantity": 6}, "too-much").status_code, 409)
        self.assertEqual(submit(keeper, receipts, receipt_input, "transit-receipt").status_code, 409)
        self.assertFalse(TransitReceipt.objects.exists())
        assign_warehouse_account(warehouse=self.warehouse, account="1410")
        self.assertEqual(submit(keeper, receipts, {**receipt_input, "receipt_date": "2026-01-14"}, "early").status_code, 409)
        receipt = submit(keeper, receipts, receipt_input, "transit-receipt")
        self.assertEqual(receipt.status_code, 201, receipt.data)
        receipt_id = receipt.data["id"]
        self.assertEqual(receipt.data, {"id": receipt_id, "quantity": 2, "company_quantity": 2, "customer_custody_quantity": 0})
        self.assertEqual(submit(keeper, receipts, {**receipt_input, "quantity": 1}, "transit-receipt").status_code, 409)
        record = TransitReceipt.objects.get(pk=receipt_id)
        self.assertLessEqual(len(record.journal_entry.source_id), 80)
        self.assertEqual(record.journal_entry.lines.get(account__code="1430").credit, Decimal("16.00"))
        self.assertEqual(record.journal_entry.lines.get(account__code="1410").debit, Decimal("16.00"))
        close_period(period, user=actor, reason="Verify exact receipt retry")
        self.assertEqual(submit(keeper, receipts, receipt_input, "transit-receipt").data, receipt.data)
        self.assertEqual(submit(keeper, receipts, receipt_input, "new-closed-period").status_code, 409)
        scope.revoked_at = timezone.now()
        scope.save(update_fields=["revoked_at"])
        self.assertEqual(submit(keeper, receipts, receipt_input, "transit-receipt").status_code, 403)
        self.assertEqual((stock_for(self.product, self.warehouse), stock_for(other, self.warehouse)), (2, 0))
        self.assertEqual(TransitReceipt.objects.count(), 1)
        self.assertTrue(verify_audit_chain()["valid"])


    def test_transit_partial_receipts_reconcile_invoice_backed_value(self):
        """Release blocker: AFN 299 must not become AFN 299.01 on physical receipt."""
        accountant, actor = self.session("rounding-accountant", "ACCOUNTANT")
        keeper, keeper_user = self.session("rounding-keeper", "WAREHOUSE_KEEPER")
        gm, _, gm_session = self.gm_session("rounding-gm")
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        seed_chart_of_accounts()
        create_period(name="Transit rounding", start_date=date(2026, 1, 15), end_date=date(2026, 1, 31))
        assign_warehouse_account(warehouse=self.warehouse, account="1410")
        UserWarehouseScope.objects.create(user=keeper_user, warehouse=self.warehouse)

        def submit(client, url, body, key):
            return client.post(url, body, format="json", HTTP_IDEMPOTENCY_KEY=key)

        created = submit(accountant, "/api/v1/purchases/drafts/", {
            **self.purchase_input(), "delivery_mode": "IN_TRANSIT", "discount": "1.00",
            "lines": [{"product": self.product.pk, "quantity": 3, "unit_price": "100.00"}],
        }, "rounding-draft")
        self.assertEqual(created.status_code, 201, created.data)
        purchase = Purchase.objects.get(pk=created.data["id"])
        self.assertEqual(purchase.total, Decimal("299.00"))
        self.assertEqual(purchase.lines.get().net_total, Decimal("299.00"))
        draft = f"/api/v1/purchases/drafts/{purchase.pk}/"
        submitted = f"/api/v1/purchases/submitted/{purchase.pk}/"
        version = accountant.get(draft).data["review_version"]
        self.assertEqual(submit(accountant, draft + "submit/", {"version": version}, "rounding-submit").status_code, 200)
        invoice = accountant.post(submitted + "invoices/", {
            "version": version,
            "file": SimpleUploadedFile("rounding.pdf", b"%PDF-1.4\n1 0 obj\n(AFN 299 invoice)\nendobj\n%%EOF\n"),
        }, format="multipart")
        self.assertEqual(invoice.status_code, 200, invoice.data)
        approved = submit(gm, submitted + "approve/", {
            "version": version, "invoice_id": invoice.data["id"], "invoice_check": "MATCHED",
        }, "rounding-approve")
        self.assertEqual(approved.status_code, 200, approved.data)
        approval = PurchaseCommercialApproval.objects.get(purchase=purchase)
        posted = submit(accountant, f"/api/v1/purchases/approved/{purchase.pk}/post/", {
            "version": version, "approval_id": approval.pk,
        }, "rounding-post")
        self.assertEqual(posted.status_code, 200, posted.data)
        source = PurchaseFinancialPosting.objects.get(approval=approval).journal_entry
        self.assertEqual(source.lines.get(account__code="1430").debit, Decimal("299.00"))
        lot = GoodsInTransitLot.objects.get(purchase=purchase)
        self.assertEqual(stock_for(self.product, self.warehouse), 0)
        url = f"/api/v1/warehouses/{self.warehouse.pk}/transit/{lot.pk}/receipts/"
        receipt_ids = []
        for index in range(3):
            values = {"quantity": 1, "receipt_date": f"2026-01-{16 + index:02d}"}
            key = f"rounding-arrival-{index}"
            received = submit(keeper, url, values, key)
            self.assertEqual(received.status_code, 201, received.data)
            receipt_ids.append(received.data["id"])
            retry = submit(keeper, url, values, key)
            self.assertEqual(retry.status_code, 201, retry.data)
            self.assertEqual(retry.data, received.data)
        lot.refresh_from_db()
        self.assertEqual(lot.remaining_quantity, 0)
        self.assertEqual(lot.status, "CLOSED")
        self.assertEqual(stock_for(self.product, self.warehouse), 3)
        records = list(TransitReceipt.objects.filter(lot=lot).order_by("id"))
        self.assertEqual([record.pk for record in records], receipt_ids)
        self.assertEqual(len({record.journal_entry_id for record in records}), 3)
        self.assertTrue(verify_audit_chain()["valid"])
        credits = [record.journal_entry.lines.get(account__code="1430").credit for record in records]
        debits = [record.journal_entry.lines.get(account__code="1410").debit for record in records]
        self.assertEqual(debits, credits)
        self.assertEqual(sum(credits, Decimal("0.00")), purchase.total,
                         f"Invoice {purchase.total}; receipt credits {credits}; unexplained 1430 residual "
                         f"{purchase.total - sum(credits, Decimal('0.00'))}")

    def test_approved_purchase_cancellation_is_terminal_permissioned_and_audited(self):
        writer, _ = self.session("cancel-purchase-writer", "ACCOUNTANT")
        gm, _, gm_session = self.gm_session("cancel-purchase-gm")
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        cancel_key = "purchases.document.cancel"
        operator, actor, _ = self.reviewer_session("cancel-purchase-operator", cancel_key)
        UserPermissionOverride.objects.create(
            user=actor, permission=Permission.objects.get(key="purchases.document.view"), effect="ALLOW",
        )
        viewer, _, _ = self.reviewer_session("cancel-purchase-viewer", "purchases.document.view")
        keeper, keeper_user = self.session("cancel-purchase-keeper", "WAREHOUSE_KEEPER")
        UserPermissionOverride.objects.create(
            user=keeper_user, permission=Permission.objects.get(key=cancel_key), effect="ALLOW",
        )
        draft = f"/api/v1/purchases/drafts/{self.purchase.pk}/"
        submitted = f"/api/v1/purchases/submitted/{self.purchase.pk}/"
        approved = f"/api/v1/purchases/approved/{self.purchase.pk}/"
        version = writer.get(draft).data["review_version"]
        values = {"version": version, "approval_id": 1, "reason": " Supplier withdrew this order. "}

        def send(client, path, body, key):
            return client.post(path, body, format="json", HTTP_IDEMPOTENCY_KEY=key)

        self.assertEqual(send(operator, approved + "cancel/", values, "draft").status_code, 409)
        self.assertEqual(send(writer, draft + "submit/", {"version": version}, "submit").status_code, 200)
        self.assertEqual(send(operator, approved + "cancel/", values, "submitted").status_code, 409)
        invoice_bytes = b"%PDF-1.4\n1 0 obj\n(Cancelled purchase invoice)\nendobj\n%%EOF\n"
        upload = writer.post(submitted + "invoices/", {
            "version": version, "file": SimpleUploadedFile("invoice.pdf", invoice_bytes),
        }, format="multipart")
        self.assertEqual(upload.status_code, 200, upload.data)
        invoice_id = upload.data["id"]
        invoice_url = f"{submitted}invoices/{invoice_id}/"
        approval_response = send(gm, submitted + "approve/", {
            "version": version, "invoice_id": invoice_id, "invoice_check": "MATCHED",
        }, "approve")
        self.assertEqual(approval_response.status_code, 200, approval_response.data)
        approval = PurchaseCommercialApproval.objects.get()
        values["approval_id"] = approval.pk
        self.assertTrue(operator.get(draft).data["submission"]["can_cancel"])
        self.assertNotIn("can_post", operator.get(draft).data["submission"])
        for client in (viewer, keeper):
            self.assertEqual(send(client, approved + "cancel/", values, "denied").status_code, 403)
        self.assertEqual(send(operator, approved + "cancel/", {**values, "reason": " "}, "blank").status_code, 400)
        self.assertEqual(send(operator, approved + "cancel/", {**values, "approval_id": approval.pk + 1},
                              "stale-approval").status_code, 409)
        self.assertEqual(send(operator, approved + "cancel/", {**values, "version": "0" * 64}, "stale-version").status_code, 409)
        with patch("purchases.approval.record_audit_event", side_effect=RuntimeError("fixture cancellation rollback")):
            self.assertEqual(send(operator, approved + "cancel/", values, "cancel-once").status_code, 500)
        self.assertFalse(PurchaseCancellation.objects.exists())
        self.assertEqual(operator.get(draft).data["status"], PurchaseStatus.APPROVED)
        for _ in range(2):
            self.assertEqual(send(operator, approved + "cancel/", values, "cancel-once").status_code, 200)
        self.assertEqual(send(operator, approved + "cancel/", values, "cancel-again").status_code, 409)
        self.assertEqual(send(gm, approved + "revoke/", values, "revoke-cancelled").status_code, 409)
        self.assertEqual(send(writer, approved + "post/", {"version": version, "approval_id": approval.pk},
                              "post-cancelled").status_code, 409)
        self.assertEqual(send(writer, draft + "submit/", {"version": version}, "resubmit-cancelled").status_code, 409)
        self.assertEqual(writer.patch(draft, {"description": "Changed"}, format="json", HTTP_IDEMPOTENCY_KEY="edit").status_code, 403)
        self.purchase.refresh_from_db()
        self.assertIsNone(self.purchase.posted_at)
        cancellation = PurchaseCancellation.objects.get(approval=approval)
        self.assertEqual((cancellation.cancelled_by, cancellation.reason), (actor, values["reason"].strip()))
        with self.assertRaises(PostedImmutabilityError):
            cancellation.delete()
        with self.assertRaises(PostedImmutabilityError):
            self.purchase.delete()
        detail = operator.get(draft).data
        self.assertEqual(detail["status"], PurchaseStatus.CANCELLED)
        self.assertNotIn("edit_fields", detail)
        self.assertEqual(detail["submission"]["approval"]["invoice_id"], invoice_id)
        self.assertEqual(detail["submission"]["cancellation"]["reason"], cancellation.reason)
        self.assertNotIn("can_cancel", detail["submission"])
        self.assertEqual(operator.get(invoice_url).content, invoice_bytes)
        self.assertEqual(viewer.get(invoice_url).status_code, 403)
        cancelled_rows = operator.get("/api/v1/purchases/cancelled/", {"q": self.purchase.document_number}).data["results"]
        self.assertEqual([(row["id"], row["status"]) for row in cancelled_rows], [(self.purchase.pk, PurchaseStatus.CANCELLED)])
        self.assertEqual(keeper.get("/api/v1/purchases/cancelled/").status_code, 403)
        self.assertEqual(writer.get("/api/v1/purchases/approved/").data["count"], 0)
        self.assertEqual(writer.get("/api/v1/purchases/posted/").data["count"], 0)
        for model in (JournalEntry, StockMovement, PartyLedgerAttribution, PurchaseFinancialPosting, PurchaseApprovalRevocation):
            self.assertFalse(model.objects.exists(), model)
        audit = AuditEvent.objects.get(entity="PurchaseCancellation", action="UPDATE")
        self.assertEqual((audit.user, audit.reason, audit.new_state["approval_id"]), (actor, cancellation.reason, approval.pk))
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
            "evidence_state": "PENDING_EVIDENCE",
        }])
        self.assertEqual(client.get(queue, {"q": "final"}).data["results"], [])
        self.assertEqual(client.get(queue, {"page_size": 101}).status_code, 400)
        detail = client.get(draft_route)
        self.assertEqual(detail.data["status"], SaleStatus.SUBMITTED)
        self.assertEqual(detail.data["review_fields"]["lines"][0]["unit_price"], "12.3456")
        self.assertEqual(detail.data["submission"], {
            "submitted_at": self.sale.submitted_at, "submitted_by": user.username, "version": version,
            "subtotal": "24.69", "total_discount": "0.00", "total": "24.69", "source_form": None,
            "evidence": {"version": version, "state": "PENDING_EVIDENCE", "files": []}, "can_attach_evidence": True,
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

    def test_only_verified_gm_can_assign_pre_authorized_reviewers_to_the_current_sale_version(self):
        writer, writer_user = self.session("assignment-sales-writer", "ACCOUNTANT")
        route = f"/api/v1/sales/drafts/{self.sale.pk}/"
        assign_url = f"/api/v1/sales/submitted/{self.sale.pk}/assign-review/"
        assigned = "/api/v1/sales/reviews/"
        version = writer.get(route).data["review_version"]
        self.assertEqual(writer.post(route + "submit/", {"version": version}, format="json",
                                     HTTP_IDEMPOTENCY_KEY="assignment-submit").status_code, 200)
        gm, gm_user, gm_session = self.gm_session("assignment-gm")

        permission = Permission.objects.get(key="sales.document.review")
        self.assertFalse(RolePermission.objects.filter(permission=permission, role__code="ACCOUNTANT").exists())
        first, first_user, _ = self.reviewer_session("first-sales-reviewer")
        second, second_user, second_grant = self.reviewer_session("second-sales-reviewer")
        data = {"version": version, "previous_assignment_id": None, "reviewer_username": first_user.username,
                "reason": "Review the submitted terms"}
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "assign-first"}
        UserPermissionOverride.objects.create(user=writer_user, effect="ALLOW",
                                              permission=Permission.objects.get(key="sales.document.assign_review"))
        self.assertEqual(writer.post(assign_url, data, **options).status_code, 403)
        self.assertEqual(gm.post(assign_url, data, **options).status_code, 403)
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        self.assertEqual(gm.get(route).data["submission"]["assign_review"], {"current": None})
        self.assertEqual(gm.post(assign_url, {**data, "reviewer_username": writer_user.username}, **options).status_code, 400)
        self.assertEqual(gm.post(assign_url, {**data, "version": "0" * 64}, **options).status_code, 409)
        self.assertEqual(first.get(assigned).data["results"], [])

        first_assignment = gm.post(assign_url, data, **options)
        self.assertEqual(first_assignment.status_code, 200, first_assignment.data)
        self.assertEqual(gm.post(assign_url, data, **options).data, first_assignment.data)
        assignment_id = first_assignment.data["id"]
        self.assertEqual(gm.get(route).data["submission"]["assign_review"]["current"]["id"], assignment_id)
        self.assertNotIn("assign_review", writer.get(route).data["submission"])
        review_url = f"{assigned}{self.sale.pk}/"
        self.assertEqual([row["id"] for row in first.get(assigned).data["results"]], [self.sale.pk])
        self.assertEqual(first.get(route).status_code, 403)
        own_review = first.get(review_url)
        self.assertEqual(own_review.status_code, 200, own_review.data)
        self.assertEqual(own_review.data["submission"]["assignment"]["id"], assignment_id)
        self.assertEqual(own_review.data["submission"]["version"], version)
        self.assertEqual(own_review.data["submitted_at"], own_review.data["submission"]["submitted_at"])
        self.assertIsNone(own_review.data["submission"]["source_form"])
        self.assertNotIn("edit_fields", own_review.data)
        self.assertEqual(second.get(review_url).status_code, 403)
        self.assertEqual(gm.post(assign_url, data, format="json", HTTP_IDEMPOTENCY_KEY="old-assignment").status_code, 409)
        reassigned = gm.post(assign_url, {**data, "previous_assignment_id": assignment_id,
                                          "reviewer_username": second_user.username},
                             format="json", HTTP_IDEMPOTENCY_KEY="assign-second")
        self.assertEqual(reassigned.status_code, 200, reassigned.data)
        self.assertEqual((first.get(review_url).status_code, second.get(review_url).status_code), (403, 200))
        second_grant.effect = "DENY"
        second_grant.save(update_fields=["effect"])
        self.assertEqual(second.get(review_url).status_code, 403)
        self.assertEqual(SaleReviewAssignment.objects.filter(sale=self.sale).count(), 2)
        self.assertEqual(AuditEvent.objects.filter(entity="SaleReviewAssignment", user=gm_user).count(), 2)
        self.assertTrue(AuditEvent.objects.filter(reason="SALE_REVIEW_ASSIGNMENT_REQUIRED", user=first_user).exists())
        self.sale.refresh_from_db()
        self.assertEqual((self.sale.status, self.sale.submitted_version), (SaleStatus.SUBMITTED, version))
        self.assertFalse(JournalEntry.objects.exists() or StockMovement.objects.exists() or PartyLedgerAttribution.objects.exists())
        self.assertTrue(verify_audit_chain()["valid"])

    def test_assigned_reviewer_can_return_a_version_and_writer_can_correct_and_resubmit(self):
        writer, writer_user = self.session("correction-writer", "ACCOUNTANT")
        previous, previous_user, _ = self.reviewer_session("previous-correction-reviewer")
        reviewer, reviewer_user, grant = self.reviewer_session("active-correction-reviewer")
        gm, _, session = self.gm_session("correction-gm")
        session.mfa_verified_at = timezone.now()
        session.save(update_fields=["mfa_verified_at"])
        route = f"/api/v1/sales/drafts/{self.sale.pk}/"
        assigned = "/api/v1/sales/reviews/"
        review_url = f"{assigned}{self.sale.pk}/"
        return_url = review_url + "return/"
        assign_url = f"/api/v1/sales/submitted/{self.sale.pk}/assign-review/"
        version = writer.get(route).data["review_version"]

        def post(client, url, data, key):
            return client.post(url, data, format="json", HTTP_IDEMPOTENCY_KEY=key)

        submitted = post(writer, route + "submit/", {"version": version}, "initial-submission")
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.sale.refresh_from_db()
        original_time = self.sale.submitted_at
        assignment = {"version": version, "reason": "Verify the price", "previous_assignment_id": None}
        old = post(gm, assign_url, {**assignment, "reviewer_username": previous_user.username}, "first-return-fixture")
        self.assertEqual(old.status_code, 200, old.data)
        new = post(gm, assign_url, {
            **assignment, "previous_assignment_id": old.data["id"], "reviewer_username": reviewer_user.username,
        }, "second-return-fixture")
        self.assertEqual(new.status_code, 200, new.data)
        reason = "قیمت واحد را با توافق مشتری برابر کنید."
        payload = {"version": version, "assignment_id": new.data["id"], "reason": reason}
        for client in (previous, writer, gm):
            self.assertEqual(post(client, return_url, payload, "unassigned-return").status_code, 403)
        self.assertEqual(post(reviewer, return_url, {**payload, "reason": " "}, "empty-return").status_code, 400)
        self.assertEqual(post(reviewer, return_url, {**payload, "version": "0" * 64}, "stale-version").status_code, 409)
        self.assertEqual(post(reviewer, return_url, {**payload, "assignment_id": old.data["id"]}, "stale-assignment").status_code, 409)
        grant.effect = "DENY"
        grant.save(update_fields=["effect"])
        self.assertEqual(post(reviewer, return_url, payload, "revoked-return").status_code, 403)
        grant.effect = "ALLOW"
        grant.save(update_fields=["effect"])

        with patch.object(AuditChainHead, "save", side_effect=RuntimeError("fixture audit rollback")):
            self.assertEqual(post(reviewer, return_url, payload, "return-once").status_code, 500)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.status, SaleStatus.SUBMITTED)
        self.assertFalse(SaleReviewReturn.objects.exists())

        for _ in range(2):
            response = post(reviewer, return_url, payload, "return-once")
            self.assertEqual((response.status_code, response.data), (200, {"id": self.sale.pk}))
        self.assertEqual(post(reviewer, return_url, {**payload, "reason": "Different reason"}, "return-once").status_code, 409)
        self.assertEqual(post(reviewer, return_url, payload, "another-return").status_code, 403)
        self.assertEqual(reviewer.get(review_url).status_code, 403)
        self.assertEqual(reviewer.get(route).status_code, 403)
        self.assertEqual(reviewer.get(assigned).data["count"], 0)
        self.assertEqual(writer.get("/api/v1/sales/submitted/").data["count"], 0)
        row, = writer.get("/api/v1/sales/drafts/").data["results"]
        self.assertEqual((row["id"], row["status"]), (self.sale.pk, SaleStatus.RETURNED))
        correction = writer.get(route).data
        self.assertEqual(correction["returned_review"]["reason"], reason)
        self.assertEqual(correction["returned_review"]["version"], version)
        self.assertNotEqual(correction["review_version"], version)
        self.assertNotIn("submission", correction)
        record = SaleReviewReturn.objects.get()
        self.assertEqual((record.submitted_by, record.submitted_at, record.assignment.version),
                         (writer_user, original_time, version))
        self.assertEqual(record.submitted_snapshot["total"], "24.69")
        with self.assertRaises(PostedImmutabilityError):
            SaleReviewReturn.objects.filter(pk=record.pk).update(reason="overwrite")
        with self.assertRaises(SalesValidationError):
            finalize_sale(sale=self.sale, user=writer_user)

        changed_line = {**self.sale_input()["lines"][0], "id": self.sale.lines.get().pk, "unit_price": "15.0000"}
        options = {"format": "json", "HTTP_IDEMPOTENCY_KEY": "save-correction"}
        self.assertEqual(writer.patch(route, {"lines": [changed_line]}, **options).status_code, 400)
        edited = writer.patch(route, {"lines": [changed_line], "correction_version": version}, **options)
        self.assertEqual(edited.status_code, 200, edited.data)
        corrected = writer.get(route).data
        new_version = corrected["review_version"]
        self.assertNotEqual(new_version, correction["review_version"])
        self.assertEqual(post(writer, route + "submit/", {"version": version}, "old-submit").status_code, 409)
        self.assertEqual(post(writer, route + "submit/", {"version": new_version}, "resubmit").status_code, 200)
        new_detail = writer.get(route).data
        self.assertEqual(new_detail["submission"]["total"], "30.00")
        self.assertEqual(new_detail["returned_review"]["version"], version)
        self.assertEqual(reviewer.get(assigned).data["count"], 0)
        self.assertEqual(reviewer.get(review_url).status_code, 403)
        self.assertEqual(gm.get(route).data["submission"]["assign_review"], {"current": None})
        self.assertEqual(AuditEvent.objects.get(entity="Sale", reason=reason).user, reviewer_user)
        event = AuditEvent.objects.get(entity="Sale", reason="Resubmitted for review")
        self.assertEqual((event.previous_state["submitted_version"], event.new_state["submitted_version"]), (version, new_version))
        record.refresh_from_db()
        self.assertEqual(record.submitted_snapshot["total"], "24.69")
        self.assertFalse(JournalEntry.objects.exists() or StockMovement.objects.exists() or PartyLedgerAttribution.objects.exists())
        self.assertTrue(verify_audit_chain()["valid"])

    def test_sale_evidence_requires_an_invoice_and_preserves_version_access_and_audit(self):
        writer, writer_user = self.session("evidence-writer", "ACCOUNTANT")
        reviewer, reviewer_user, _ = self.reviewer_session("evidence-reviewer")
        outsider, _, _ = self.reviewer_session("evidence-unassigned")
        keeper, _ = self.session("evidence-keeper", "WAREHOUSE_KEEPER")
        gm, _, gm_session = self.gm_session("evidence-gm")
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        draft_url = f"/api/v1/sales/drafts/{self.sale.pk}/"
        review_url = f"/api/v1/sales/reviews/{self.sale.pk}/"
        assignment_url = f"/api/v1/sales/submitted/{self.sale.pk}/assign-review/"
        commercial_queue = "/api/v1/sales/submitted/"
        version = writer.get(draft_url).data["review_version"]
        png = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+lIukAAAAASUVORK5CYII=")
        filename = "فاکتور نمونه.png"

        def attach(client, kind="INVOICE", content=png, name=filename, target_version=version):
            return client.post(draft_url + "evidence/", {
                "version": target_version, "kind": kind, "file": SimpleUploadedFile(name, content, content_type="image/png"),
            }, format="multipart")

        def change(client, url, data, key):
            return client.post(url, data, format="json", HTTP_IDEMPOTENCY_KEY=key)

        self.assertEqual(attach(writer).status_code, 409)
        submitted = change(writer, draft_url + "submit/", {"version": version}, "evidence-submit")
        self.assertEqual(submitted.status_code, 200, submitted.data)
        pending = writer.get(draft_url).data["submission"]
        self.assertTrue(pending["can_attach_evidence"])
        self.assertEqual(pending["evidence"], {"version": version, "state": "PENDING_EVIDENCE", "files": []})
        self.assertEqual(writer.get(commercial_queue).data["results"][0]["evidence_state"], "PENDING_EVIDENCE")
        for client in (reviewer, outsider, keeper):
            self.assertEqual(attach(client).status_code, 403)
        self.assertEqual(attach(writer, target_version="0" * 64).status_code, 409)
        self.assertEqual(attach(writer, content=b"not a PNG").status_code, 400)
        self.assertEqual(attach(writer, name="invoice.html").status_code, 400)
        self.assertEqual(attach(writer, kind=["INVOICE", "SUPPORTING"]).status_code, 400)
        self.assertEqual(attach(writer, content=b"x" * (MAX_EVIDENCE_BYTES + 9000)).status_code, 413)
        with patch.object(AuditChainHead, "save", side_effect=RuntimeError("fixture audit rollback")):
            self.assertEqual(attach(writer).status_code, 500)
        self.assertFalse(SaleEvidence.objects.exists())

        other = attach(writer, kind="SUPPORTING", name="note.png")
        self.assertEqual(other.status_code, 200, other.data)
        self.assertEqual(writer.get(draft_url).data["submission"]["evidence"]["state"], "PENDING_EVIDENCE")
        invoice = attach(writer)
        self.assertEqual(invoice.status_code, 200, invoice.data)
        invoice_id = invoice.data["id"]
        self.assertEqual(attach(writer, name="duplicate.png").data, {"id": invoice_id})
        self.assertEqual(SaleEvidence.objects.count(), 2)
        with self.assertRaises(PostedImmutabilityError):
            SaleEvidence.objects.filter(pk=invoice_id).update(filename="changed.png")
        self.assertEqual(writer.get(commercial_queue).data["results"][0]["evidence_state"], "INVOICE_ATTACHED")
        self.assertEqual(writer.get(draft_url).data["submission"]["evidence"]["files"][0]["filename"], filename)
        self.assertEqual(AuditEvent.objects.get(entity="SaleEvidence", entity_id=str(invoice_id)).new_state["sha256"],
                         hashlib.sha256(png).hexdigest())

        reviewer_data = {"reviewer_username": reviewer_user.username, "reason": "Review the invoice",
                         "previous_assignment_id": None, "version": version}
        assigned = change(gm, assignment_url, reviewer_data, "evidence-assign")
        self.assertEqual(assigned.status_code, 200, assigned.data)
        assignment_id = assigned.data["id"]
        evidence_url = f"{review_url}evidence/{invoice_id}/"
        writer_download = f"{draft_url}evidence/{invoice_id}/"
        self.assertEqual(outsider.get(evidence_url).status_code, 403)
        self.assertEqual(reviewer.get(writer_download).status_code, 403)
        self.assertEqual(keeper.get(writer_download).status_code, 403)
        self.assertEqual(reviewer.get(f"{review_url}evidence/{invoice_id + 1000}/").status_code, 403)
        self.assertNotIn("can_attach_evidence", reviewer.get(review_url).data["submission"])
        self.assertEqual(reviewer.head(evidence_url).status_code, 200)
        self.assertFalse(AuditEvent.objects.filter(entity="SaleEvidence", action="ACCESS_GRANTED").exists())
        download = reviewer.get(evidence_url)
        self.assertEqual((download.status_code, download.content), (200, png))
        self.assertEqual(download["Content-Type"], "application/octet-stream")
        self.assertIn("attachment; filename*=utf-8''", download["Content-Disposition"])
        self.assertEqual(download["Cache-Control"], "private, no-store")
        self.assertEqual(download["X-Content-Type-Options"], "nosniff")
        self.assertTrue(AuditEvent.objects.filter(entity="SaleEvidence", action="ACCESS_GRANTED", user=reviewer_user).exists())

        returned = change(reviewer, review_url + "return/", {
            "assignment_id": assignment_id, "version": version, "reason": "Correct the price",
        }, "evidence-return")
        self.assertEqual(returned.status_code, 200, returned.data)
        self.assertEqual(reviewer.get(evidence_url).status_code, 403)
        correction = writer.get(draft_url).data
        self.assertEqual(correction["returned_review"]["evidence"]["state"], "INVOICE_ATTACHED")
        self.assertEqual(writer.get(writer_download).content, png)
        next_version = correction["review_version"]
        resubmitted = change(writer, draft_url + "submit/", {"version": next_version}, "evidence-resubmit")
        self.assertEqual(resubmitted.status_code, 200, resubmitted.data)
        state = writer.get(draft_url).data
        self.assertEqual(state["submission"]["evidence"], {"version": next_version, "state": "PENDING_EVIDENCE", "files": []})
        self.assertEqual(state["returned_review"]["evidence"]["files"][0]["id"], invoice_id)
        reassigned = change(gm, assignment_url, {**reviewer_data, "version": next_version}, "evidence-assign-new")
        self.assertEqual(reassigned.status_code, 200, reassigned.data)
        self.assertEqual(reviewer.get(evidence_url).status_code, 403)
        self.assertEqual(attach(writer).status_code, 409)
        self.assertEqual(SaleEvidence.objects.get(pk=invoice_id).uploaded_by, writer_user)
        with self.assertRaises(SalesValidationError):
            finalize_sale(sale=self.sale, user=writer_user)
        self.assertFalse(JournalEntry.objects.exists() or StockMovement.objects.exists() or PartyLedgerAttribution.objects.exists())
        self.assertTrue(verify_audit_chain()["valid"])

    def test_only_verified_gm_can_approve_an_exact_invoice_and_revoke_for_correction(self):
        writer, _ = self.session("approval-writer", "ACCOUNTANT")
        reviewer, reviewer_user, _ = self.reviewer_session("approval-reviewer")
        gm, gm_user, gm_session = self.gm_session("approval-gm")
        self.sale.created_by = gm_user
        self.sale.save(update_fields=["created_by"])
        permission = Permission.objects.get(key="sales.document.approve")
        self.assertEqual(list(RolePermission.objects.filter(permission=permission).values_list("role__code", flat=True)), ["GM"])
        UserPermissionOverride.objects.create(user=reviewer_user, permission=permission, effect="ALLOW")
        draft_url = f"/api/v1/sales/drafts/{self.sale.pk}/"
        approve_url = f"/api/v1/sales/submitted/{self.sale.pk}/approve/"
        assignment_url = f"/api/v1/sales/submitted/{self.sale.pk}/assign-review/"
        approved_url = "/api/v1/sales/approved/"
        revoke_url = f"{approved_url}{self.sale.pk}/revoke/"
        review_url = f"/api/v1/sales/reviews/{self.sale.pk}/"
        initial_version = writer.get(draft_url).data["review_version"]
        png = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+lIukAAAAASUVORK5CYII=")

        def change(client, url, data, key):
            return client.post(url, data, format="json", HTTP_IDEMPOTENCY_KEY=key)

        def attach(kind, version):
            response = writer.post(draft_url + "evidence/", {
                "version": version, "kind": kind, "file": SimpleUploadedFile("invoice.png", png, content_type="image/png"),
            }, format="multipart")
            self.assertEqual(response.status_code, 200, response.data)
            return response.data["id"]

        response = change(writer, draft_url + "submit/", {"version": initial_version}, "approval-submit")
        self.assertEqual(response.status_code, 200, response.data)
        payload = {"version": initial_version, "invoice_id": 1, "invoice_check": "MATCHED"}
        self.assertEqual(change(gm, approve_url, payload, "approval-without-mfa").status_code, 403)
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        assignment = change(gm, assignment_url, {
            "version": initial_version, "reviewer_username": reviewer_user.username,
            "reason": "Review the invoice", "previous_assignment_id": None,
        }, "approval-assignment")
        self.assertEqual(assignment.status_code, 200, assignment.data)
        self.assertEqual(change(writer, approve_url, payload, "writer-approval").status_code, 403)
        self.assertEqual(change(reviewer, approve_url, payload, "reviewer-approval").status_code, 403)
        self.assertNotIn("can_approve", reviewer.get(review_url).data["submission"])
        self.assertNotIn("can_approve", writer.get(draft_url).data["submission"])
        self.assertTrue(gm.get(draft_url).data["submission"]["can_approve"])
        self.assertEqual(change(gm, approve_url, payload, "missing-invoice").status_code, 400)
        supporting_id = attach("SUPPORTING", initial_version)
        self.assertEqual(change(gm, approve_url, {**payload, "invoice_id": supporting_id}, "supporting").status_code, 400)
        invoice_id = attach("INVOICE", initial_version)
        payload["invoice_id"] = invoice_id
        self.assertEqual(change(gm, approve_url, {**payload, "invoice_check": "unchecked"}, "unchecked").status_code, 400)
        self.assertEqual(change(gm, approve_url, {**payload, "version": "0" * 64}, "old-approval").status_code, 409)
        SaleEvidence._base_manager.filter(pk=invoice_id).update(content=b"corrupted fixture")
        self.assertEqual(change(gm, approve_url, payload, "corrupted-invoice").status_code, 503)
        SaleEvidence._base_manager.filter(pk=invoice_id).update(content=png)
        with patch.object(AuditChainHead, "save", side_effect=RuntimeError("fixture audit rollback")):
            self.assertEqual(change(gm, approve_url, payload, "approve-once").status_code, 500)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.status, SaleStatus.SUBMITTED)
        self.assertFalse(SaleCommercialApproval.objects.exists())

        for _ in range(2):
            response = change(gm, approve_url, payload, "approve-once")
            self.assertEqual((response.status_code, response.data), (200, {"id": self.sale.pk}))
        self.assertEqual(change(gm, approve_url, payload, "approve-again").status_code, 409)
        approval = SaleCommercialApproval.objects.get()
        self.assertEqual((approval.invoice_id, approval.version, approval.approved_by), (invoice_id, initial_version, gm_user))
        self.assertEqual(approval.submitted_snapshot["total"], "24.69")
        self.assertEqual(AuditEvent.objects.get(entity="SaleCommercialApproval", action="APPROVE").new_state["invoice_check"], "MATCHED")
        self.assertEqual(writer.get("/api/v1/sales/submitted/").data["count"], 0)
        approved, = writer.get(approved_url, {"q": self.sale.document_number}).data["results"]
        self.assertEqual((approved["status"], approved["approved_at"]), (SaleStatus.APPROVED, approval.approved_at))
        detail = writer.get(draft_url).data
        self.assertEqual(detail["submission"]["approval"]["invoice_id"], invoice_id)
        self.assertNotIn("edit_fields", detail)
        self.assertNotIn("can_revoke_approval", detail["submission"])
        self.assertTrue(gm.get(draft_url).data["submission"]["can_revoke_approval"])
        self.assertEqual(writer.get(f"{draft_url}evidence/{invoice_id}/").content, png)
        self.assertEqual(reviewer.get(review_url).status_code, 403)
        self.assertEqual(writer.patch(draft_url, {"channel": "RETAIL"}, format="json",
                                      HTTP_IDEMPOTENCY_KEY="approved-edit").status_code, 403)
        with self.assertRaises(PostedImmutabilityError):
            self.sale.lines.update(unit_price=Decimal("1.00"))
        with self.assertRaises(PostedImmutabilityError):
            approval.delete()
        with self.assertRaises(SalesValidationError):
            finalize_sale(sale=self.sale, user=gm_user)

        revocation = {"version": initial_version, "approval_id": approval.pk, "reason": "Correct the invoice quantity"}
        self.assertEqual(change(reviewer, revoke_url, revocation, "reviewer-revoke").status_code, 403)
        self.assertEqual(change(gm, revoke_url, {**revocation, "reason": "  "}, "blank-revoke").status_code, 400)
        self.assertEqual(change(gm, revoke_url, {**revocation, "approval_id": approval.pk + 1}, "stale-revoke").status_code, 409)
        with patch.object(AuditChainHead, "save", side_effect=RuntimeError("fixture audit rollback")):
            self.assertEqual(change(gm, revoke_url, revocation, "revoke-once").status_code, 500)
        self.assertFalse(SaleApprovalRevocation.objects.exists())
        self.assertEqual(writer.get(approved_url).data["count"], 1)
        for _ in range(2):
            self.assertEqual(change(gm, revoke_url, revocation, "revoke-once").status_code, 200)
        self.assertEqual(change(gm, revoke_url, revocation, "revoke-again").status_code, 409)
        self.assertEqual(SaleApprovalRevocation.objects.get().reason, revocation["reason"])
        self.assertEqual(writer.get(approved_url).data["count"], 0)
        correction = writer.get(draft_url).data
        self.assertEqual(correction["status"], SaleStatus.RETURNED)
        self.assertTrue(correction["returned_review"]["approval_revoked"])
        self.assertEqual(correction["returned_review"]["reason"], revocation["reason"])
        self.assertIn("edit_fields", correction)
        corrected_version = correction["review_version"]
        self.assertNotEqual(corrected_version, initial_version)
        self.assertEqual(change(writer, draft_url + "submit/", {"version": corrected_version}, "approval-resubmit").status_code, 200)
        self.assertEqual(change(gm, approve_url, {**payload, "version": corrected_version}, "old-invoice").status_code, 400)
        corrected_invoice = attach("INVOICE", corrected_version)
        response = change(gm, approve_url, {**payload, "version": corrected_version, "invoice_id": corrected_invoice}, "approve-corrected")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(SaleCommercialApproval.objects.count(), 2)
        self.assertEqual(SaleApprovalRevocation.objects.count(), 1)
        self.assertFalse(JournalEntry.objects.exists() or StockMovement.objects.exists() or PartyLedgerAttribution.objects.exists())
        self.assertTrue(verify_audit_chain()["valid"])

    def test_approved_sale_posting_links_the_journal_and_applies_exact_warehouse_cogs_once(self):
        accountant, actor = self.session("posting-accountant", "ACCOUNTANT")
        keeper, keeper_user = self.session("posting-keeper", "WAREHOUSE_KEEPER")
        gm, gm_user, gm_session = self.gm_session("posting-gm")
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        post_permission = Permission.objects.get(key="sales.document.post")
        UserPermissionOverride.objects.create(user=keeper_user, permission=post_permission, effect="ALLOW")
        draft_url = f"/api/v1/sales/drafts/{self.sale.pk}/"
        post_url = f"/api/v1/sales/approved/{self.sale.pk}/post/"
        approve_url = f"/api/v1/sales/submitted/{self.sale.pk}/approve/"
        version = accountant.get(draft_url).data["review_version"]
        line_id = self.sale.lines.get().pk
        wh_b = create_warehouse(name="Posting second warehouse", name_fa="گدام دوم")
        allocations = [
            {"line_id": line_id, "warehouse_id": self.warehouse.pk, "quantity": 1},
            {"line_id": line_id, "warehouse_id": wh_b.pk, "quantity": 1},
        ]
        payload = {"version": version, "approval_id": 1, "allocations": allocations}

        def change(client, url, values, key):
            return client.post(url, values, format="json", HTTP_IDEMPOTENCY_KEY=key)

        self.assertEqual(change(accountant, post_url, payload, "post-draft").status_code, 409)
        self.assertEqual(change(accountant, draft_url + "submit/", {"version": version}, "post-submit").status_code, 200)
        self.assertEqual(change(accountant, post_url, payload, "post-submitted").status_code, 409)
        png = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+lIukAAAAASUVORK5CYII=")
        invoice = accountant.post(draft_url + "evidence/", {
            "version": version, "kind": "INVOICE", "file": SimpleUploadedFile("invoice.png", png, content_type="image/png"),
        }, format="multipart")
        self.assertEqual(invoice.status_code, 200, invoice.data)
        invoice_id = invoice.data["id"]
        approved = change(gm, approve_url, {"version": version, "invoice_id": invoice_id, "invoice_check": "MATCHED"},
                          "post-approve")
        self.assertEqual(approved.status_code, 200, approved.data)
        approval = SaleCommercialApproval.objects.get(sale=self.sale)
        payload["approval_id"] = approval.pk
        self.assertTrue(accountant.get(draft_url).data["submission"]["can_post"])
        self.assertEqual(change(keeper, post_url, payload, "post-keeper").status_code, 403)
        denied = UserPermissionOverride.objects.create(user=actor, permission=post_permission, effect="DENY")
        self.assertEqual(change(accountant, post_url, payload, "post-denied").status_code, 403)
        self.assertNotIn("can_post", accountant.get(draft_url).data["submission"])
        denied.delete()
        self.assertEqual(change(accountant, post_url, {**payload, "approval_id": approval.pk + 1}, "post-old").status_code, 409)
        no_period = change(accountant, post_url, payload, "post-no-period")
        self.assertEqual((no_period.status_code, no_period.data["error"]["code"]), (409, "sale_post_period"))

        seed_chart_of_accounts()
        period = create_period(name="Posting fixture", start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
        no_stock = change(accountant, post_url, payload, "post-no-stock")
        self.assertEqual((no_stock.status_code, no_stock.data["error"]["code"]), (409, "sale_post_stock"))
        for wh, cost in ((self.warehouse, "4.0000"), (wh_b, "6.0000")):
            receive_stock(product=self.product, warehouse=wh, quantity=4, unit_cost=cost,
                          currency=self.sale.currency, movement_date=self.sale.sale_date, reference="Fixture receipt")
        missing_mapping = change(accountant, post_url, payload, "post-no-mapping")
        self.assertEqual((missing_mapping.status_code, missing_mapping.data["error"]["code"]), (409, "sale_post_stock"))
        assign_warehouse_account(warehouse=self.warehouse, account="1410")
        assign_warehouse_account(warehouse=wh_b, account="1420")
        close_period(period, user=gm_user, reason="Closed fixture")
        closed = change(accountant, post_url, payload, "post-closed")
        self.assertEqual((closed.status_code, closed.data["error"]["code"]), (409, "sale_post_period"))
        reopen_period(period, user=gm_user, reason="Continue fixture")
        self.assertEqual(change(accountant, post_url, {**payload, "allocations": allocations[:1]}, "post-short").status_code, 400)
        duplicate_rows = [allocations[0], allocations[0]]
        self.assertEqual(change(accountant, post_url, {**payload, "allocations": duplicate_rows}, "post-duplicate").status_code, 400)
        bad_line = [{**allocations[0], "line_id": line_id + 999}, allocations[1]]
        self.assertEqual(change(accountant, post_url, {**payload, "allocations": bad_line}, "post-other-line").status_code, 400)
        SaleEvidence._base_manager.filter(pk=invoice_id).update(content=b"corrupted fixture")
        self.assertEqual(change(accountant, post_url, payload, "post-bad-invoice").status_code, 503)
        SaleEvidence._base_manager.filter(pk=invoice_id).update(content=png)
        SaleLine._base_manager.filter(pk=line_id).update(quantity=3)
        self.assertEqual(change(accountant, post_url, payload, "post-changed-terms").status_code, 409)
        SaleLine._base_manager.filter(pk=line_id).update(quantity=2)

        with patch("sales.services.record_audit_event", side_effect=RuntimeError("fixture final posting audit rollback")):
            self.assertEqual(change(accountant, post_url, payload, "post-once").status_code, 500)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.status, SaleStatus.APPROVED)
        self.assertFalse(JournalEntry.objects.exists() or SaleLineWarehouseAllocation.objects.exists()
                         or CustomerOwnershipEntitlement.objects.exists() or PartyLedgerAttribution.objects.exists())
        self.assertEqual([stock_for(self.product, wh) for wh in (self.warehouse, wh_b)], [4, 4])
        for _ in range(2):
            response = change(accountant, post_url, payload, "post-once")
            self.assertEqual((response.status_code, response.data), (200, {"id": self.sale.pk}))
        self.assertEqual(change(accountant, post_url, payload, "post-again").status_code, 409)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.status, SaleStatus.FINALIZED)
        self.assertEqual(self.sale.journal_entry.number, f"JE-{self.sale.document_number}")
        self.assertEqual(JournalEntry.objects.filter(source_type="SALE").count(), 1)
        self.assertEqual(JournalEntry.objects.filter(source_type="SALES_COGS").count(), 2)
        self.assertEqual([stock_for(self.product, wh) for wh in (self.warehouse, wh_b)], [3, 3])
        self.assertEqual(account_balance(Account.objects.get(code="5100"))["balance"], Decimal("10.00"))
        self.assertEqual(account_balance(Account.objects.get(code="1310"))["balance"], Decimal("24.69"))
        self.assertTrue(PartyLedgerAttribution.objects.filter(party=self.customer).exists())
        ledger_url = f"/api/v1/parties/{self.customer.pk}/ledger/"
        ledger_params = {"currency": "AFN", "balance_type": "RECEIVABLE"}
        linked, = accountant.get(ledger_url, ledger_params).data["results"]
        self.assertEqual(linked["journal"]["document"], {"domain": "sales", "id": self.sale.pk})
        denied_document = UserPermissionOverride.objects.create(
            user=actor, permission=Permission.objects.get(key="sales.document.view"), effect="DENY",
        )
        masked, = accountant.get(ledger_url, ledger_params).data["results"]
        self.assertEqual(masked["journal"]["number"], self.sale.journal_entry.number)
        self.assertNotIn("document", masked["journal"])
        self.assertEqual(accountant.get(draft_url).status_code, 403)
        denied_document.delete()
        self.assertEqual(CustomerOwnershipEntitlement.objects.filter(sale_line_id=line_id).count(), 1)
        self.assertFalse(CustomerCustodyEvent.objects.exists())
        audit = AuditEvent.objects.get(entity="Sale", entity_id=str(self.sale.pk), action="POST")
        self.assertEqual((audit.user_id, audit.new_state["approval_id"], audit.new_state["submitted_version"]),
                         (actor.pk, approval.pk, version))
        posted, = accountant.get("/api/v1/sales/posted/").data["results"]
        self.assertEqual((posted["id"], posted["status"]), (self.sale.pk, SaleStatus.FINALIZED))
        self.assertEqual(accountant.get("/api/v1/sales/approved/").data["count"], 0)
        submission = accountant.get(draft_url).data["submission"]
        self.assertEqual(submission["posting"]["journal_number"], self.sale.journal_entry.number)
        self.assertEqual(len(submission["posting"]["allocations"]), 2)
        self.assertEqual([row["checked_quantity"] for row in submission["posting"]["allocations"]], [0, 0])
        self.assertNotIn("can_post", submission)
        for permission_key, hidden_field in (
            ("accounting.journal.view", "journal_number"),
            ("warehouses.warehouse.view", "allocations"),
        ):
            with self.subTest(permission=permission_key):
                blocked = UserPermissionOverride.objects.create(
                    user=actor, permission=Permission.objects.get(key=permission_key), effect="DENY",
                )
                detail = accountant.get(draft_url)
                blocked.delete()
                self.assertEqual(detail.status_code, 200, detail.data)
                expected = submission["posting"].copy()
                del expected[hidden_field]
                self.assertEqual(detail.data["submission"]["posting"], expected)

        def check_progress():
            detail = accountant.get(draft_url)
            self.assertEqual(detail.status_code, 200, detail.data)
            return {row["warehouse_id"]: row["checked_quantity"]
                    for row in detail.data["submission"]["posting"]["allocations"]}

        journal_count = JournalEntry.objects.count()
        movement_count = StockMovement.objects.count()
        check = prepare_warehouse_check(sale_line=line_id, warehouse=wh_b, quantity=1,
                                        number="WC-POSTED-FIXTURE", user=actor)
        self.assertEqual(check_progress(), {self.warehouse.pk: 0, wh_b.pk: 0})
        finalize_warehouse_check(check=check, user=actor)
        self.assertEqual(check_progress(), {self.warehouse.pk: 0, wh_b.pk: 1})
        cancel_warehouse_check(check=check, reversal_date=self.sale.sale_date, reason="Goods still in custody",
                               user=actor, idempotency_key="cancel-posted-fixture", confirm_not_delivered=True)
        self.assertEqual(check_progress(), {self.warehouse.pk: 0, wh_b.pk: 0})

        check_permission = Permission.objects.get(key="sales.warehousecheck.issue")
        check_url = f"/api/v1/sales/warehouses/{self.warehouse.pk}/checks/"
        other_warehouse_url = f"/api/v1/sales/warehouses/{wh_b.pk}/checks/"
        allocations_by_warehouse = dict(SaleLineWarehouseAllocation.objects.filter(sale_line_id=line_id).values_list(
            "warehouse_id", "id",
        ))
        issue = {"allocation_id": allocations_by_warehouse[self.warehouse.pk], "quantity": 1}
        self.assertEqual(change(keeper, check_url, issue, "scope-required").status_code, 403)
        scope = UserWarehouseScope.objects.create(user=keeper_user, warehouse=self.warehouse)
        self.assertEqual(keeper.get(check_url).status_code, 403)
        UserPermissionOverride.objects.create(user=keeper_user, permission=check_permission, effect="ALLOW")
        self.assertEqual(keeper.get(other_warehouse_url).status_code, 403)
        self.assertEqual(keeper.get(draft_url).status_code, 403)
        self.assertEqual(gm.get(check_url).status_code, 403)
        UserPermissionOverride.objects.create(user=actor, permission=check_permission, effect="ALLOW")
        UserWarehouseScope.objects.create(user=actor, warehouse=self.warehouse)
        self.assertEqual(accountant.get(check_url).status_code, 403)
        listing = keeper.get(check_url)
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual(listing.data["results"], [{
            "id": issue["allocation_id"], "quantity": 1, "checked_quantity": 0,
            "document_number": self.sale.document_number, "product_code": self.product.code,
            "product_name": self.product.name, "product_name_fa": self.product.name_fa,
        }])
        self.assertEqual(change(keeper, check_url, {"allocation_id": allocations_by_warehouse[wh_b.pk], "quantity": 1},
                                "wrong-allocation").status_code, 409)
        self.assertEqual(change(keeper, check_url, {**issue, "quantity": 2}, "too-many").status_code, 409)
        self.assertEqual(change(keeper, check_url, {**issue, "quantity": True}, "boolean-quantity").status_code, 400)
        created = change(keeper, check_url, issue, "issue-once")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(set(created.data), {"id", "number", "quantity", "issued_at"})
        self.assertEqual(change(keeper, check_url, issue, "issue-once").data, created.data)
        self.assertEqual(change(keeper, check_url, issue, "already-checked").status_code, 409)
        self.assertEqual(keeper.get(check_url).data["count"], 0)
        self.assertEqual(check_progress(), {self.warehouse.pk: 1, wh_b.pk: 0})
        self.assertEqual(AuditEvent.objects.get(entity="WarehouseCheck", entity_id=str(created.data["id"]),
                                                action="POST").user_id, keeper_user.pk)

        issued = WarehouseCheck.objects.get(pk=created.data["id"])
        handover_url = f"/api/v1/sales/warehouses/{self.warehouse.pk}/handovers/"
        other_handover_url = f"/api/v1/sales/warehouses/{wh_b.pk}/handovers/"
        handover = {"check_id": issued.pk, "confirmed": True}
        permission = Permission.objects.get(key="sales.warehousecheck.confirm_handover")
        UserPermissionOverride.objects.create(user=keeper_user, permission=permission, effect="ALLOW")
        self.assertEqual(keeper.get(handover_url).status_code, 403)
        self.assertEqual(change(keeper, handover_url, handover, "handover-keeper").status_code, 403)
        gm_session.mfa_verified_at = None
        gm_session.save(update_fields=["mfa_verified_at"])
        self.assertEqual(change(gm, handover_url, handover, "handover-unverified").status_code, 403)
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        self.assertTrue(gm.get(f"/api/v1/warehouses/{self.warehouse.pk}/").data["can_confirm_sale_handovers"])
        self.assertEqual([row["id"] for row in gm.get(handover_url).data["results"]], [issued.pk])
        self.assertEqual(change(gm, other_handover_url, handover, "handover-wrong-warehouse").status_code, 409)
        self.assertEqual(change(gm, other_handover_url, {**handover, "check_id": check.pk},
                                "handover-cancelled").status_code, 409)
        for confirmation in (False, "true"):
            self.assertEqual(change(gm, handover_url, {**handover, "confirmed": confirmation},
                                    "handover-invalid").status_code, 400)
        with self.assertRaisesMessage(ReturnValidationError, "exceeds actually released quantity"):
            create_sales_return(sale_line=self.sale.lines.get(), warehouse=self.warehouse, quantity=1,
                                return_date=self.sale.sale_date, reason="Awaiting actual delivery", user=actor)
        custody_count = CustomerCustodyEvent.objects.count()
        with patch("sales.warehouse_checks.record_audit_event", side_effect=RuntimeError("fixture handover audit rollback")):
            self.assertEqual(change(gm, handover_url, handover, "handover-confirm").status_code, 500)
        self.assertFalse(WarehouseCheckHandover.objects.exists())
        confirmed = change(gm, handover_url, handover, "handover-confirm")
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(change(gm, handover_url, handover, "handover-repeat").data, confirmed.data)
        event = WarehouseCheckHandover.objects.get(warehouse_check=issued)
        self.assertEqual(event.confirmed_by_id, gm_user.pk)
        self.assertEqual(AuditEvent.objects.filter(entity="WarehouseCheckHandover", entity_id=str(event.pk),
                                                   action="CREATE").count(), 1)
        self.assertEqual(gm.get(handover_url).data["count"], 0)
        self.assertEqual(CustomerCustodyEvent.objects.count(), custody_count)
        projection = accountant.get(draft_url).data["submission"]["posting"]["allocations"]
        self.assertEqual({row["warehouse_id"]: row["delivered_quantity"] for row in projection},
                         {self.warehouse.pk: 1, wh_b.pk: 0})
        with self.assertRaisesMessage(SalesValidationError, "has a confirmed physical handover"):
            cancel_warehouse_check(check=issued, reversal_date=self.sale.sale_date, reason="Incorrect cancellation",
                                   user=actor, idempotency_key="cancel-delivered", confirm_not_delivered=True)
        with self.assertRaises(PostedImmutabilityError):
            WarehouseCheckHandover.objects.filter(pk=event.pk).update(confirmed_by=actor)

        scope.revoked_at = timezone.now()
        scope.save(update_fields=["revoked_at"])
        self.assertEqual(change(keeper, check_url, issue, "issue-once").status_code, 403)
        self.assertEqual((JournalEntry.objects.count(), StockMovement.objects.count()), (journal_count, movement_count))
        self.assertEqual(accountant.get(f"{draft_url}evidence/{invoice_id}/").content, png)
        revoke_url = f"/api/v1/sales/approved/{self.sale.pk}/revoke/"
        self.assertEqual(change(gm, revoke_url, {"version": version, "approval_id": approval.pk, "reason": "Test"},
                                "revoke-posted").status_code, 409)
        with self.assertRaises(PostedImmutabilityError):
            self.sale.delete()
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

    def test_document_register_filters_by_inclusive_jalali_date_and_authorized_counterparty(self):
        client, user = self.session("draft-register-filters", "ACCOUNTANT")
        from core.dates import gregorian_to_jalali
        day = gregorian_to_jalali(self.sale.sale_date)
        localized_day = day.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
        for domain, document, counterparty in (
            ("purchases", self.purchase, self.supplier), ("sales", self.sale, self.customer),
        ):
            url = f"/api/v1/{domain}/drafts/"
            params = {"q": "READ", "jalali_from": localized_day, "jalali_to": day.replace("/", "-"),
                      "counterparty": counterparty.name.lower()}
            result = client.get(url, params)
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual([row["id"] for row in result.data["results"]], [document.pk])
            self.assertEqual(client.get(url, {**params, "counterparty": "unrelated"}).data["results"], [])
            self.assertEqual(client.get(url, {"jalali_from": "1406/01/01"}).data["results"], [])
            for invalid in ("jalali_to=1404/12/30", "jalali_to=1404-12/01", "jalali_from=1405/01/01&jalali_to=1404/01/01",
                            "counterparty=foo&counterparty=bar"):
                self.assertEqual(client.get(url + "?" + invalid).status_code, 400)

        UserPermissionOverride.objects.create(user=user, permission=Permission.objects.get(key="parties.party.view"), effect="DENY")
        self.assertEqual(client.get(url, {"counterparty": self.customer.name}).status_code, 403)
        allowed = client.get(url, {"jalali_from": day})
        self.assertEqual(allowed.status_code, 200)
        self.assertFalse(allowed.data["can_search_counterparty"])
        self.assertTrue(AuditEvent.objects.filter(user=user, reason="DOCUMENT_COUNTERPARTY_SEARCH_DENIED").exists())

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

    def test_posted_purchase_return_links_exact_receipt_and_posts_once(self):
        from purchases.models import PurchaseReturn, PurchaseReturnReversal, PurchaseReturnStatus, SupplierRefund, SupplierRefundReversal

        writer, actor = self.session("purchase-return-accountant", "ACCOUNTANT")
        viewer, _, _ = self.reviewer_session("purchase-return-viewer", "purchases.document.view")
        keeper, keeper_user = self.session("purchase-return-keeper", "WAREHOUSE_KEEPER")
        operator, _, _ = self.reviewer_session("purchase-return-no-view", "purchases.document.reverse")
        UserPermissionOverride.objects.create(
            user=keeper_user, permission=Permission.objects.get(key="purchases.document.reverse"), effect="ALLOW",
        )
        gm, manager, gm_session = self.gm_session("purchase-return-gm")
        gm_session.mfa_verified_at = timezone.now()
        gm_session.save(update_fields=["mfa_verified_at"])
        draft = f"/api/v1/purchases/drafts/{self.purchase.pk}/"
        submitted = f"/api/v1/purchases/submitted/{self.purchase.pk}/"
        approved = f"/api/v1/purchases/approved/{self.purchase.pk}/"
        url = f"/api/v1/purchases/posted/{self.purchase.pk}/returns/"

        def send(client, path, values, key):
            return client.post(path, values, format="json", HTTP_IDEMPOTENCY_KEY=key)

        self.assertEqual(writer.get(url).status_code, 403)
        version = writer.get(draft).data["review_version"]
        self.assertEqual(send(writer, draft + "submit/", {"version": version}, "return-submit").status_code, 200)
        invoice = writer.post(submitted + "invoices/", {"version": version, "file": SimpleUploadedFile(
            "invoice.pdf", b"%PDF-1.4\n1 0 obj\n(Purchase return fixture)\nendobj\n%%EOF\n",
        )}, format="multipart")
        self.assertEqual(invoice.status_code, 200, invoice.data)
        self.assertEqual(send(gm, submitted + "approve/", {
            "version": version, "invoice_id": invoice.data["id"], "invoice_check": "MATCHED",
        }, "return-approve").status_code, 200)
        approval = PurchaseCommercialApproval.objects.get(purchase=self.purchase)
        day = self.purchase.purchase_date
        period = create_period(name="Purchase return period", start_date=day, end_date=day)
        seed_chart_of_accounts()
        assign_warehouse_account(warehouse=self.warehouse, account="1410")
        self.assertEqual(send(writer, approved + "post/", {"version": version, "approval_id": approval.pk},
                              "return-original-post").status_code, 200)
        legacy = post_purchase(purchase=self.next_purchase, user=actor)
        self.assertEqual(writer.get(f"/api/v1/purchases/posted/{legacy.pk}/returns/").status_code, 403)
        source, = writer.get(url).data["sources"]
        self.assertEqual((source["received_quantity"], source["remaining_quantity"], source["warehouse_quantity"]), (2, 2, 4))
        foreign = StockMovement.objects.get(reference=f"{legacy.document_number}:LINE:{legacy.lines.get().pk}")
        body = {"source_movement_id": source["id"], "quantity": 1, "return_date": day.isoformat(), "reason": "Damaged item"}
        for client in (viewer, operator, keeper):
            self.assertEqual(send(client, url, body, "denied").status_code, 403)
        visible = viewer.get(url).data
        self.assertFalse(visible["can_create"])
        self.assertEqual(visible["sources"], [])
        self.assertEqual(keeper.get(url).status_code, 403)
        self.assertEqual(send(writer, url, {**body, "source_movement_id": foreign.pk}, "foreign").status_code, 400)
        self.assertEqual(send(writer, url, {**body, "quantity": "1"}, "string").status_code, 400)
        self.assertEqual(send(writer, url, {**body, "quantity": 3}, "excess").status_code, 409)
        close_period(period, user=manager, reason="Verify blocked return")
        blocked = send(writer, url, body, "return-once")
        self.assertEqual((blocked.status_code, blocked.data["error"]["code"]), (409, "purchase_return_period"))
        reopen_period(period, user=manager, reason="Post a return")
        with patch("purchases.services.record_audit_event", side_effect=RuntimeError("fixture purchase return rollback")):
            self.assertEqual(send(writer, url, body, "return-once").status_code, 500)
        self.assertFalse(PurchaseReturn.objects.exists())
        self.assertEqual(stock_for(self.product, self.warehouse), 4)
        first = send(writer, url, body, "return-once")
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(send(writer, url, {**body, "reason": "Changed"}, "return-once").status_code, 409)
        self.assertEqual(send(writer, url, {**body, "quantity": 2}, "excess-after-first").status_code, 409)
        close_period(period, user=manager, reason="Verify retry against a posted return")
        retry = send(writer, url, body, "return-once")
        self.assertEqual((retry.status_code, retry.data), (201, first.data))
        returned = PurchaseReturn.objects.get()
        self.assertEqual((returned.pk, returned.amount, returned.purchase_id, returned.inventory_return.source_movement_id),
                         (first.data["id"], Decimal("12.35"), self.purchase.pk, source["id"]))
        self.assertEqual(returned.journal_entry.lines.get(account__code="2110").debit, Decimal("12.35"))
        self.assertEqual(returned.journal_entry.lines.get(account__code="1410").credit, Decimal("12.35"))
        self.assertEqual(PartyLedgerAttribution.objects.get(journal_line__entry=returned.journal_entry).party, self.supplier)
        self.assertEqual(stock_for(self.product, self.warehouse), 3)
        updated = writer.get(url).data
        self.assertEqual(updated["sources"][0]["remaining_quantity"], 1)
        self.assertEqual(updated["history"]["results"][0]["journal_number"], returned.journal_entry.number)
        self.assertTrue(updated["history"]["results"][0]["can_reverse"])
        self.assertNotIn("journal_number", viewer.get(url).data["history"]["results"][0])
        reversal_url = f"{url}{returned.pk}/reverse/"
        undo = {"reason": "Receipt inspection corrected the return"}
        for client in (viewer, operator, keeper):
            self.assertEqual(send(client, reversal_url, undo, "reversal-denied").status_code, 403)
        self.assertEqual(send(writer, f"{url}{returned.pk + 1}/reverse/", undo, "other-return").status_code, 403)
        self.assertEqual(send(writer, reversal_url, {"reason": " "}, "blank-reason").status_code, 400)
        blocked = send(writer, reversal_url, undo, "reverse-once")
        self.assertEqual((blocked.status_code, blocked.data["error"]["code"]), (409, "purchase_return_period"))
        refunds_url = f"{url}{returned.pk}/refunds/"
        same_refund_payload = {"claim_amount": "5.00", "refund_currency": "AFN", "refund_date": day.isoformat(),
                               "reason": "Cash received for part of the return"}
        blocked = send(writer, refunds_url, same_refund_payload, "post-refund")
        self.assertEqual((blocked.status_code, blocked.data["error"]["code"]), (409, "purchase_refund_post_period"))
        reopen_period(period, user=manager, reason="Post a return reversal")
        Currency.objects.create(code="USD", name="US Dollar")
        Currency.objects.create(code="EUR", name="Euro", is_active=False)
        entry = writer.get(refunds_url).data["entry"]
        self.assertEqual((entry["remaining_claim"], entry["currencies"]), ("12.35", ["AFN", "USD"]))
        for client in (viewer, operator, keeper):
            self.assertEqual(send(client, refunds_url, same_refund_payload, "refund-post-denied").status_code, 403)
        for changes, expected in (
            ({"claim_amount": 5}, 400), ({"claim_amount": "0"}, 400), ({"claim_amount": "12.36"}, 409),
            ({"refund_currency": "EUR"}, 409), ({"refund_currency": "USD"}, 409),
            ({"claim_amount": "0.01", "refund_currency": "USD", "rate": "999"}, 409),
            ({"refund_date": "2026-01-14"}, 409), ({"refund_amount": "5.00"}, 400),
        ):
            self.assertEqual(send(writer, refunds_url, {**same_refund_payload, **changes}, "post-refund").status_code, expected)
        with patch("purchases.supplier_refund_services.record_audit_event", side_effect=RuntimeError("refund rollback")):
            self.assertEqual(send(writer, refunds_url, same_refund_payload, "post-refund").status_code, 500)
        self.assertFalse(SupplierRefund.objects.exists())
        response = send(writer, refunds_url, same_refund_payload, "post-refund")
        self.assertEqual(response.status_code, 201, response.data)
        refund = SupplierRefund.objects.get(pk=response.data["id"])
        self.assertEqual(refund.journal_entry.lines.get(account__code="1110").debit, Decimal("5.00"))
        self.assertEqual(refund.journal_entry.lines.get(account__code="2110").credit, Decimal("5.00"))
        close_period(period, user=manager, reason="Verify exact posting retry after period closes")
        retry = send(writer, refunds_url, same_refund_payload, "post-refund")
        self.assertEqual((retry.status_code, retry.data), (201, response.data))
        reopen_period(period, user=manager, reason="Record foreign-currency refund")
        self.assertEqual(send(writer, refunds_url, {**same_refund_payload, "claim_amount": "3.00"}, "post-refund").status_code, 409)
        foreign_payload = {**same_refund_payload, "claim_amount": "7.00", "refund_currency": "USD", "rate": "70"}
        response = send(writer, refunds_url, foreign_payload, "post-foreign-refund")
        self.assertEqual(response.status_code, 201, response.data)
        foreign_refund = SupplierRefund.objects.get(pk=response.data["id"])
        self.assertEqual(writer.get(refunds_url).data["entry"]["remaining_claim"], "0.35")
        self.assertEqual(send(writer, refunds_url, {**same_refund_payload, "claim_amount": "0.36"}, "over-remaining").status_code, 409)
        self.assertEqual(stock_for(self.product, self.warehouse), 3)
        refund_row, = writer.get(url).data["history"]["results"]
        self.assertTrue(refund_row["refund_blocks_reversal"])
        self.assertTrue(refund_row["can_view_refunds"])
        self.assertFalse(refund_row["can_reverse"])
        refund_block = send(writer, reversal_url, undo, "reverse-once")
        self.assertEqual((refund_block.status_code, refund_block.data["error"]["code"]), (409, "purchase_return_refunded"))
        refund_reverse = f"{refunds_url}{refund.pk}/reverse/"
        foreign_reverse = f"{refunds_url}{foreign_refund.pk}/reverse/"
        refund_undo = {"reason": "Supplier refund voided"}
        for client in (viewer, operator, keeper):
            self.assertEqual(client.get(refunds_url).status_code, 403)
            self.assertEqual(send(client, refund_reverse, refund_undo, "refund-denied").status_code, 403)
        refund_viewer, refund_reader, _ = self.reviewer_session("supplier-refund-reader", "purchases.supplierrefund.view")
        self.assertEqual(refund_viewer.get(refunds_url).status_code, 403)
        UserPermissionOverride.objects.create(
            user=refund_reader, permission=Permission.objects.get(key="purchases.document.view"), effect="ALLOW",
        )
        read_only = refund_viewer.get(refunds_url)
        self.assertEqual(read_only.status_code, 200, read_only.data)
        self.assertIsNone(read_only.data["entry"])
        self.assertEqual(send(refund_viewer, refunds_url, same_refund_payload, "refund-read-only").status_code, 403)
        self.assertTrue(all(not row["can_reverse"] and "journal_number" not in row and "claim_journal_number" not in row
                            for row in read_only.data["results"]))
        self.assertEqual(send(refund_viewer, refund_reverse, refund_undo, "refund-read-only").status_code, 403)
        page = writer.get(refunds_url + "?page_size=1")
        self.assertEqual((page.status_code, page.data["count"], len(page.data["results"])), (200, 2, 1))
        foreign_row, = page.data["results"]
        self.assertEqual((foreign_row["id"], foreign_row["claim_amount"], foreign_row["claim_currency"],
                          foreign_row["refund_amount"], foreign_row["refund_currency"]),
                         (foreign_refund.pk, "7.00", "AFN", "0.10", "USD"))
        self.assertEqual(foreign_row["claim_journal_number"], foreign_refund.cross_currency_refund.claim_journal.number)
        self.assertTrue(foreign_row["can_reverse"])
        self.assertEqual(writer.get(f"{url}999999999/refunds/").status_code, 403)
        self.assertEqual(send(writer, f"{refunds_url}999999999/reverse/", refund_undo, "foreign-refund").status_code, 403)
        self.assertEqual(send(writer, refund_reverse, {"reason": " "}, "refund-reason").status_code, 400)
        close_period(period, user=manager, reason="Verify blocked refund reversal")
        blocked = send(writer, foreign_reverse, refund_undo, "foreign-refund-once")
        self.assertEqual((blocked.status_code, blocked.data["error"]["code"]), (409, "purchase_refund_period"))
        reopen_period(period, user=manager, reason="Correct recorded supplier refunds")
        with patch("purchases.supplier_refund_services.record_audit_event", side_effect=RuntimeError("refund rollback")):
            self.assertEqual(send(writer, foreign_reverse, refund_undo, "foreign-refund-once").status_code, 500)
        self.assertFalse(SupplierRefundReversal.objects.exists())
        self.assertFalse(JournalEntry.objects.filter(reverses=foreign_refund.journal_entry).exists())
        response = send(writer, foreign_reverse, refund_undo, "foreign-refund-once")
        self.assertEqual((response.status_code, response.data), (200, {"id": foreign_refund.pk}))
        self.assertTrue(writer.get(url).data["history"]["results"][0]["refund_blocks_reversal"])
        self.assertEqual(send(writer, refund_reverse, refund_undo, "refund-once").status_code, 200)
        self.assertEqual(writer.get(refunds_url).data["entry"]["remaining_claim"], "12.35")
        self.assertEqual(stock_for(self.product, self.warehouse), 3)
        self.assertTrue(writer.get(url).data["history"]["results"][0]["can_reverse"])
        close_period(period, user=manager, reason="Verify exact retry across a closed period")
        self.assertEqual(send(writer, foreign_reverse, refund_undo, "foreign-refund-once").status_code, 200)
        reopen_period(period, user=manager, reason="Verify the remaining purchase return correction")
        self.assertEqual(send(writer, foreign_reverse, {"reason": "Changed"}, "foreign-refund-once").status_code, 409)
        self.assertEqual(send(writer, foreign_reverse, refund_undo, "foreign-refund-twice").status_code, 409)
        claim_reversal = JournalEntry.objects.get(reverses=foreign_refund.cross_currency_refund.claim_journal)
        cash_reversal = JournalEntry.objects.get(reverses=foreign_refund.journal_entry)
        self.assertEqual((claim_reversal.lines.get(account__code="2110").debit, cash_reversal.lines.get(account__code="1110").credit),
                         (Decimal("7.00"), Decimal("0.10")))
        foreign_history = writer.get(refunds_url).data["results"][0]
        self.assertEqual((foreign_history["status"], foreign_history["reversal"]["reason"]), ("REVERSED", refund_undo["reason"]))
        self.assertEqual(foreign_history["reversal"]["claim_journal_number"], claim_reversal.number)
        self.assertEqual(foreign_history["reversal"]["journal_number"], cash_reversal.number)
        restricted_history = refund_viewer.get(refunds_url).data["results"][0]["reversal"]
        self.assertNotIn("claim_journal_number", restricted_history)
        self.assertNotIn("journal_number", restricted_history)
        self.assertEqual(AuditEvent.objects.filter(entity="SupplierRefund", action="REVERSE").count(), 2)
        with patch("purchases.services.record_audit_event", side_effect=RuntimeError("fixture reversal rollback")):
            self.assertEqual(send(writer, reversal_url, undo, "reverse-once").status_code, 500)
        self.assertFalse(PurchaseReturnReversal.objects.exists())
        self.assertEqual(stock_for(self.product, self.warehouse), 3)
        reversal_response = send(writer, reversal_url, undo, "reverse-once")
        self.assertEqual((reversal_response.status_code, reversal_response.data), (200, {"id": returned.pk}))
        self.assertIsNone(writer.get(refunds_url).data["entry"])
        self.assertEqual(send(writer, refunds_url, same_refund_payload, "post-to-reversed-return").status_code, 409)
        self.assertEqual(send(writer, refunds_url, same_refund_payload, "post-refund").data, {"id": refund.pk})
        self.assertEqual(send(writer, reversal_url, undo, "second-reversal").status_code, 409)
        self.assertEqual(send(writer, reversal_url, {"reason": "Changed"}, "reverse-once").status_code, 409)
        returned.refresh_from_db()
        reversal = PurchaseReturnReversal.objects.get(purchase_return=returned)
        self.assertEqual(returned.status, PurchaseReturnStatus.REVERSED)
        self.assertEqual(reversal.stock_movement.quantity, 1)
        self.assertEqual(reversal.journal_entry.reverses, returned.journal_entry)
        self.assertEqual(reversal.journal_entry.lines.get(account__code="2110").credit, Decimal("12.35"))
        self.assertEqual(reversal.journal_entry.lines.get(account__code="1410").debit, Decimal("12.35"))
        self.assertEqual(PartyLedgerAttribution.objects.get(journal_line__entry=reversal.journal_entry).party, self.supplier)
        self.assertEqual(stock_for(self.product, self.warehouse), 4)
        restored = writer.get(url).data
        self.assertEqual(restored["sources"][0]["remaining_quantity"], 2)
        record, = restored["history"]["results"]
        self.assertFalse(record["can_reverse"])
        self.assertEqual(record["reversal"]["journal_number"], reversal.journal_entry.number)
        self.assertEqual(record["reversal"]["reason"], undo["reason"])
        self.assertNotIn("journal_number", viewer.get(url).data["history"]["results"][0]["reversal"])
        self.assertEqual(AuditEvent.objects.filter(entity="PurchaseReturn", entity_id=str(returned.pk), action="REVERSE").count(), 1)
        close_period(period, user=manager, reason="Verify retry against a posted reversal")
        retry = send(writer, reversal_url, undo, "reverse-once")
        self.assertEqual((retry.status_code, retry.data), (200, reversal_response.data))
        reopen_period(period, user=manager, reason="Verify restored original receipt quantity")
        self.assertEqual(send(writer, url, {**body, "quantity": 2}, "return-after-reversal").status_code, 201)
        self.assertEqual(stock_for(self.product, self.warehouse), 2)
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.status, PurchaseStatus.POSTED)
        ledger_url = f"/api/v1/parties/{self.supplier.pk}/ledger/"
        ledger_params = {"currency": "AFN", "balance_type": "PAYABLE"}
        unlinked = post_journal(
            number="JE-UNLINKED-PURCHASE-REF", posting_date=day, description="Matching source text only",
            source_type="PURCHASE", source_id=self.purchase.document_number, currency=self.purchase.currency,
            lines=[{"account": Account.objects.get(code="1410"), "debit": "1.00"},
                   {"account": Account.objects.get(code="2110"), "credit": "1.00"}],
        )
        attribute_journal_line(unlinked.lines.get(account__code="2110"), party=self.supplier, user=actor)
        reply = writer.get(ledger_url, ledger_params)
        self.assertEqual(reply.status_code, 200, reply.data)
        projected = {row["journal"]["number"]: row["journal"] for row in reply.data["results"]}
        original = PurchaseFinancialPosting.objects.get(approval=approval).journal_entry
        for journal in (original, returned.journal_entry, reversal.journal_entry, refund.journal_entry,
                        foreign_refund.cross_currency_refund.claim_journal, claim_reversal):
            with self.subTest(journal=journal.number):
                self.assertEqual(projected[journal.number]["document"], {"domain": "purchases", "id": self.purchase.pk})
        self.assertNotIn("document", projected[unlinked.number])
        UserPermissionOverride.objects.create(
            user=actor, permission=Permission.objects.get(key="purchases.document.view"), effect="DENY",
        )
        visible = writer.get(ledger_url, ledger_params)
        self.assertEqual(visible.status_code, 200, visible.data)
        self.assertTrue(all("document" not in row["journal"] for row in visible.data["results"]))
        self.assertEqual(writer.get(draft).status_code, 403)
        self.assertTrue(verify_audit_chain()["valid"])
