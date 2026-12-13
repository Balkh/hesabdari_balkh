"""A2: actual session-backed API, domain writes and privacy regression tests."""
import base64
from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounting.coa import seed_chart_of_accounts
from accounting.models import Account, JournalEntry
from accounting.services import post_journal
from currencies.models import Currency
from inventory.models import StockMovement
from party_ledger.models import PartyLedgerAttribution
from party_ledger.services import attribute_journal_line, open_party_balance
from security.audit_chain import verify_audit_chain
from security.models import (
    AuditChainHead, AuditEvent, Permission, Role, UserPermissionOverride,
    UserRoleAssignment,
)
from security.session_service import register_login_session

from .models import Party
from .services import create_party


@override_settings(ERP_RBAC_ENFORCEMENT=True)
class PartyManagementApiTests(TestCase):
    url = "/api/v1/parties/"
    password = "strong-test-password"
    summary_fields = {"id", "name", "name_fa", "is_customer", "is_supplier", "is_active"}

    def setUp(self):
        self.party = create_party(name="Alpha", name_fa="الف", is_customer=True,
                                  phone="secret-phone", address="secret-address",
                                  note="secret-note")
        self.both = create_party(name="Beta", is_customer=True, is_supplier=True)
        self.supplier = create_party(name="Gamma", is_supplier=True, is_active=False)
        self.detail = f"{self.url}{self.party.pk}/"
        self.active = f"{self.detail}active/"

    def client_for(self, username, role=None, *, register=True, csrf=False, mfa=False):
        user = get_user_model().objects.create_user(username=username, password=self.password)
        if role:
            assignment = UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code=role))
            if role == "GM":
                from security.gm_slot import claim_gm_slot

                claim_gm_slot(assignment)
        client = APIClient(enforce_csrf_checks=csrf)
        self.assertTrue(client.login(username=username, password=self.password))
        if register:
            register_login_session(user, client.session.session_key,
                                   mfa_verified_at=timezone.now() if mfa else None)
        return client, user

    def override(self, user, action, effect):
        return UserPermissionOverride.objects.create(
            user=user, permission=Permission.objects.get(key=f"parties.party.{action}"),
            effect=effect,
        )

    def financial_counts(self):
        return tuple(m.objects.count() for m in
                     (JournalEntry, StockMovement, PartyLedgerAttribution))

    def test_list_search_filter_pagination_and_no_private_fields(self):
        client, _ = self.client_for("a2-list", "ACCOUNTANT")
        response = client.get(self.url, {"role": "customer", "active": "true", "page_size": 1})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(response.data["results"][0]["id"], self.party.pk)
        self.assertEqual(set(response.data["results"][0]), self.summary_fields)
        page2 = client.get(self.url, {"role": "customer", "page_size": 1, "page": 2})
        self.assertEqual(page2.data["results"][0]["id"], self.both.pk)
        for query, expected in (({"q": "الف"}, self.party.pk),
                                ({"role": "both"}, self.both.pk),
                                ({"active": "false"}, self.supplier.pk)):
            result = client.get(self.url, query)
            self.assertEqual(result.status_code, 200)
            self.assertEqual([row["id"] for row in result.data["results"]], [expected])
        self.assertEqual(client.get(self.url, {"q": "secret-phone"}).data["count"], 0)
        self.assertEqual(client.head(self.url).status_code, 200)

    def test_list_query_count_does_not_grow_with_rows(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        client, _ = self.client_for("a2-queries", "ACCOUNTANT")
        for index in range(20):
            create_party(name=f"Extra {index}", is_customer=True)
        with CaptureQueriesContext(connection) as small:
            one = client.get(self.url, {"page_size": 1})
        with CaptureQueriesContext(connection) as large:
            many = client.get(self.url, {"page_size": 20})
        self.assertEqual(one.status_code, 200)
        self.assertEqual(many.status_code, 200)
        self.assertEqual(len(one.data["results"]), 1)
        self.assertEqual(len(many.data["results"]), 20)
        self.assertLessEqual(len(large), len(small) + 1)

    def test_bad_queries_rejected(self):
        client, _ = self.client_for("a2-bad-query", "ACCOUNTANT")
        for query in ("page=0", "page_size=101", "page=100001", "role=invalid",
                      "active=1", "q=a&q=b", "phone=secret"):
            with self.subTest(query=query):
                response = client.get(f"{self.url}?{query}")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["error"]["code"], "http_400")
                self.assertIsInstance(response.data["error"]["details"], dict)

    def test_non_object_json_payloads_are_validation_errors(self):
        client, _ = self.client_for("a2-non-object", "ACCOUNTANT")
        before = verify_audit_chain()
        for method, url in ((client.post, self.url), (client.patch, self.detail),
                            (client.post, self.active)):
            for payload in ([], ["not an object"], 42, "not an object"):
                with self.subTest(url=url, payload=payload):
                    response = method(url, payload, format="json")
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertEqual(response.data["error"]["code"], "http_400")
                    self.assertIsInstance(response.data["error"]["details"], dict)
        self.assertEqual(Party.objects.count(), 3)
        self.party.refresh_from_db()
        self.assertEqual(self.party.name, "Alpha")
        self.assertTrue(self.party.is_active)
        self.assertEqual(verify_audit_chain(), before)

    def test_additional_permission_failure_does_not_expose_private_fields(self):
        from security.authorization import resolve_operation

        client, _ = self.client_for("a2-projection-failure", "ACCOUNTANT")

        def resolve_with_failure(user, operation, **kwargs):
            if operation.operation_id == "parties.party.object.edit":
                raise RuntimeError("injected additional projection check failure")
            return resolve_operation(user, operation, **kwargs)

        with patch("security.authorization.resolve_operation", side_effect=resolve_with_failure):
            response = client.get(self.detail)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(set(response.data), self.summary_fields | {"can_view_ledger"})

    def test_detail_projection_respects_effective_edit_deny(self):
        client, user = self.client_for("a2-detail", "ACCOUNTANT")
        detail = client.get(self.detail)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["phone"], "secret-phone")
        self.assertEqual(set(detail.data), self.summary_fields | {"phone", "address", "note", "can_view_ledger"})
        self.override(user, "edit", "DENY")
        detail = client.get(self.detail)
        self.assertEqual(set(detail.data), self.summary_fields | {"can_view_ledger"})
        self.assertEqual(client.patch(self.detail, {"name": "Denied"}, format="json").status_code, 403)
        self.party.refresh_from_db()
        self.assertEqual(self.party.name, "Alpha")

    def test_view_only_grant_is_minimized_and_cannot_mutate(self):
        client, user = self.client_for("a2-view-only")
        self.override(user, "view", "ALLOW")
        self.assertEqual(set(client.get(self.detail).data), self.summary_fields)
        self.assertEqual(client.patch(self.detail, {"name": "Denied"}, format="json").status_code, 403)
        self.assertEqual(client.post(self.active, {"is_active": False}, format="json").status_code, 403)

    def test_ledger_uses_attributed_currency_and_type_with_full_range_balances(self):
        client, actor = self.client_for("party-ledger-accountant", "ACCOUNTANT")
        seed_chart_of_accounts()
        afn = Currency.objects.create(code="AFN", name="Afghani", is_base=True)
        usd = Currency.objects.create(code="USD", name="US Dollar")

        def opening(party, currency, balance_type, amount, day):
            open_party_balance(party=party, currency=currency, balance_type=balance_type, amount=amount,
                               posting_date=day, user=actor, **({} if currency.is_base else {"rate": "70", "rate_date": day}))

        opening(self.both, afn, "PAYABLE", "100", date(2026, 1, 4))
        opening(self.both, afn, "PAYABLE", "50", date(2026, 1, 5))
        opening(self.both, afn, "RECEIVABLE", "31", date(2026, 1, 5))
        opening(self.both, usd, "PAYABLE", "2", date(2026, 1, 5))
        opening(self.supplier, afn, "PAYABLE", "900", date(2026, 1, 5))
        Currency.objects.filter(pk=usd.pk).update(is_active=False)
        settlement = post_journal(
            number="JE-PARTY-SETTLEMENT", posting_date=date(2026, 1, 6), description="Supplier settlement",
            source_type="PAYMENT", source_id="PAY-PARTY-TEST", currency=afn, created_by=actor,
            lines=[{"account": Account.objects.get(code="2110"), "debit": "20.00"},
                   {"account": Account.objects.get(code="1110"), "credit": "20.00"}],
        )
        attribute_journal_line(settlement.lines.get(account__code="2110"), party=self.both, user=actor)
        before_counts = self.financial_counts()
        path = f"{self.url}{self.both.pk}/ledger/"
        self.assertTrue(client.get(f"{self.url}{self.both.pk}/").data["can_view_ledger"])
        options = client.get(path)
        self.assertEqual(options.status_code, 200, options.data)
        self.assertEqual(options.data["dimensions"], [
            {"currency": "AFN", "balance_type": "RECEIVABLE"}, {"currency": "AFN", "balance_type": "PAYABLE"},
            {"currency": "USD", "balance_type": "PAYABLE"},
        ])
        params = {"currency": "AFN", "balance_type": "PAYABLE", "date_from": "2026-01-05", "page_size": 1}
        first = client.get(path, params)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual((first.data["opening_balance"], first.data["closing_balance"], first.data["count"]), ("100.00", "130.00", 2))
        self.assertEqual(first.data["results"][0]["running_balance"], "150.00")
        second = client.get(path, {**params, "page": 2}).data
        result, = second["results"]
        self.assertEqual((result["debit"], result["credit"], result["running_balance"]), ("20.00", "0.00", "130.00"))
        self.assertEqual(result["journal"]["source_id"], "PAY-PARTY-TEST")
        foreign = client.get(path, {"currency": "USD", "balance_type": "PAYABLE"}).data
        self.assertEqual((foreign["closing_balance"], foreign["count"]), ("2.00", 1))
        self.assertEqual(client.get(path, {**params, "date_to": "2026-01-03"}).status_code, 400)
        self.assertEqual(client.get(path + "?currency=AFN&currency=USD&balance_type=PAYABLE").status_code, 400)
        self.assertEqual(client.get(f"{self.url}999999999/ledger/").status_code, 403)
        self.assertEqual(client.post(path, {}, format="json").status_code, 403)

        def grant(user, key):
            UserPermissionOverride.objects.create(user=user, permission=Permission.objects.get(key=key), effect="ALLOW")

        reader, user = self.client_for("party-ledger-report-only")
        grant(user, "accounting.report.view")
        self.assertEqual(reader.get(path).status_code, 403)
        grant(user, "parties.party.view")
        restricted = reader.get(path, {**params, "page": 2}).data
        self.assertFalse(restricted["can_view_journals"])
        self.assertEqual(restricted["results"][0]["running_balance"], "130.00")
        self.assertNotIn("journal", restricted["results"][0])
        directory, user = self.client_for("party-ledger-directory-only")
        grant(user, "parties.party.view")
        self.assertEqual(directory.get(path).status_code, 403)
        keeper, user = self.client_for("party-ledger-mixed", "WAREHOUSE_KEEPER")
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code="ACCOUNTANT"))
        self.assertEqual(keeper.get(path).status_code, 403)
        self.assertEqual(self.financial_counts(), before_counts)

    def test_keeper_global_reads_denied_including_mixed_roles(self):
        client, user = self.client_for("a2-keeper", "WAREHOUSE_KEEPER")
        for path in (self.url, self.detail, f"{self.url}999999999/"):
            self.assertEqual(client.get(path).status_code, 403)
            self.assertEqual(client.head(path).status_code, 403)
        self.assertEqual(client.patch(self.detail, {"name": "Denied"}, format="json").status_code, 403)
        self.assertEqual(client.post(self.active, {"is_active": False}, format="json").status_code, 403)
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code="ACCOUNTANT"))
        self.assertEqual(client.get(self.url).status_code, 403)
        self.assertEqual(client.get(self.detail).status_code, 403)
        self.assertTrue(AuditEvent.objects.filter(user=user, action="PERMISSION_DENIED",
                                                  reason="PARTY_SCOPE_UNRESOLVED").exists())
        self.assertTrue(verify_audit_chain()["valid"])

    def test_expired_keeper_assignment_does_not_limit_accountant(self):
        client, user = self.client_for("a2-expired-keeper", "ACCOUNTANT")
        now = timezone.now()
        UserRoleAssignment.objects.create(
            user=user, role=Role.objects.get(code="WAREHOUSE_KEEPER"),
            start_at=now - timedelta(days=2), end_at=now - timedelta(days=1),
        )
        self.assertEqual(client.get(self.url).status_code, 200)

    def test_unregistered_anonymous_no_grant_and_basic_denied(self):
        no_role, _ = self.client_for("a2-no-grant")
        unregistered, _ = self.client_for("a2-unregistered", "ACCOUNTANT", register=False)
        basic = APIClient()
        basic.credentials(HTTP_AUTHORIZATION="Basic " + base64.b64encode(
            f"a2-unregistered:{self.password}".encode()).decode())
        for client in (APIClient(), no_role, unregistered, basic):
            self.assertEqual(client.get(self.url).status_code, 403)
            self.assertEqual(client.get(self.detail).status_code, 403)
            self.assertEqual(client.patch(self.detail, {"name": "Denied"}, format="json").status_code, 403)

    @override_settings(ERP_RBAC_ENFORCEMENT=False, ERP_RBAC_ALLOW_AUTHENTICATED_ONLY=True)
    def test_dev_compatibility_not_accepted_for_read_or_update(self):
        client, _ = self.client_for("a2-bypass", "ACCOUNTANT")
        self.assertEqual(client.get(self.url).status_code, 403)
        self.assertEqual(client.get(self.detail).status_code, 403)
        self.assertEqual(client.patch(self.detail, {"name": "Denied"}, format="json").status_code, 403)
        self.assertEqual(client.post(self.active, {"is_active": False}, format="json").status_code, 403)

    def test_missing_typed_target_denied_even_for_gm(self):
        client, user = self.client_for("a2-gm", "GM", mfa=True)
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code="WAREHOUSE_KEEPER"))
        self.assertEqual(client.get(self.url).status_code, 200)
        missing = f"{self.url}999999999/"
        self.assertEqual(client.get(missing).status_code, 403)
        self.assertEqual(client.patch(missing, {"name": "Missing"}, format="json").status_code, 403)
        self.assertEqual(client.post(missing + "active/", {"is_active": False}, format="json").status_code, 403)
        self.assertEqual(client.get(self.detail).status_code, 200)

    def test_patch_keeps_other_fields_and_audits_without_financial_effect(self):
        client, user = self.client_for("a2-edit", "ACCOUNTANT")
        before = self.financial_counts()
        response = client.patch(self.detail, {"name_fa": "الف جدید", "is_supplier": True}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, {"id": self.party.pk})
        self.party.refresh_from_db()
        self.assertEqual(self.party.name_fa, "الف جدید")
        self.assertTrue(self.party.is_customer and self.party.is_supplier)
        self.assertEqual(self.party.phone, "secret-phone")
        self.assertEqual(self.financial_counts(), before)
        self.assertTrue(AuditEvent.objects.filter(entity="Party", entity_id=str(self.party.pk),
                                                  user=user, action="UPDATE").exists())
        self.assertTrue(verify_audit_chain()["valid"])

    def test_invalid_patch_noop_and_delete(self):
        client, _ = self.client_for("a2-invalid", "ACCOUNTANT")
        before = AuditEvent.objects.filter(entity="Party").count()
        for data in ({}, {"is_customer": False}, {"is_active": False}, {"balance": 2},
                     {"name": ""}, {"name": "x" * 201}, {"phone": 12}, {"is_supplier": "true"}):
            with self.subTest(data=data):
                self.assertEqual(client.patch(self.detail, data, format="json").status_code, 400)
        self.assertEqual(client.patch(self.detail, {"name": "Alpha"}, format="json").status_code, 200)
        self.assertNotIn(client.delete(self.detail).status_code, (200, 204))
        self.assertEqual(AuditEvent.objects.filter(entity="Party").count(), before)
        self.party.refresh_from_db()
        self.assertEqual(self.party.name, "Alpha")
        self.assertTrue(self.party.is_customer and self.party.is_active)

    def test_active_toggle_requires_distinct_grant_and_is_idempotent(self):
        client, user = self.client_for("a2-active", "ACCOUNTANT")
        before = self.financial_counts()
        for data in ({}, {"is_active": "false"}, {"is_active": False, "name": "wrong"}):
            self.assertEqual(client.post(self.active, data, format="json").status_code, 400)
        self.assertEqual(client.post(self.active, {"is_active": False, "reason": "inactive"}, format="json").status_code, 200)
        self.party.refresh_from_db()
        self.assertFalse(self.party.is_active)
        updates = AuditEvent.objects.filter(entity="Party", entity_id=str(self.party.pk), action="UPDATE")
        self.assertEqual(updates.count(), 1)
        self.assertEqual(client.post(self.active, {"is_active": False}, format="json").status_code, 200)
        self.assertEqual(updates.count(), 1)
        self.assertEqual(client.post(self.active, {"is_active": True}, format="json").status_code, 200)
        self.party.refresh_from_db()
        self.assertTrue(self.party.is_active)
        self.assertEqual(updates.count(), 2)
        self.override(user, "deactivate", "DENY")
        self.assertEqual(client.post(self.active, {"is_active": False}, format="json").status_code, 403)
        self.assertEqual(client.patch(self.detail, {"name": "Still allowed"}, format="json").status_code, 200)
        self.assertEqual(self.financial_counts(), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_mutation_audit_failure_rolls_back_both_operations(self):
        client, _ = self.client_for("a2-rollback", "ACCOUNTANT")
        before = self.financial_counts()
        chain = verify_audit_chain()
        with patch.object(AuditChainHead, "save", side_effect=RuntimeError("test head save failure")):
            self.assertEqual(client.patch(self.detail, {"name": "Failed"}, format="json").status_code, 500)
            self.assertEqual(client.post(self.active, {"is_active": False}, format="json").status_code, 500)
        self.party.refresh_from_db()
        self.assertEqual(self.party.name, "Alpha")
        self.assertTrue(self.party.is_active)
        self.assertEqual(self.financial_counts(), before)
        self.assertEqual(verify_audit_chain(), chain)

    def test_csrf_required_for_patch_and_active(self):
        client, _ = self.client_for("a2-csrf", "ACCOUNTANT", csrf=True)
        self.assertEqual(client.patch(self.detail, {"name": "Denied"}, format="json").status_code, 403)
        self.assertEqual(client.post(self.active, {"is_active": False}, format="json").status_code, 403)
        self.assertEqual(client.get("/api/v1/security/csrf/").status_code, 200)
        token = client.cookies["csrftoken"].value
        self.assertEqual(client.patch(self.detail, {"name": "Allowed"}, format="json", HTTP_X_CSRFTOKEN=token).status_code, 200)
        self.assertEqual(client.post(self.active, {"is_active": False}, format="json", HTTP_X_CSRFTOKEN=token).status_code, 200)
