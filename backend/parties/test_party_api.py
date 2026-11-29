"""Real HTTP/session/database checks for the first Party operation."""
import base64
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounting.models import JournalEntry
from inventory.models import StockMovement
from party_ledger.models import PartyLedgerAttribution
from security.audit_chain import verify_audit_chain
from security.mfa_models import SecurityMFARequirement
from security.models import AuditChainHead, AuditEvent, Role, UserRoleAssignment
from security.session_service import register_login_session

from .models import Party


@override_settings(ERP_RBAC_ENFORCEMENT=True)
class PartyCreateApiTests(TestCase):
    url = "/api/v1/parties/"
    password = "strong-test-password"

    def session_client(self, username, role=None, *, register=True, csrf=False, mfa=False):
        user = get_user_model().objects.create_user(username=username, password=self.password)
        if role:
            assignment = UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code=role))
            if role == "GM":
                from security.gm_slot import claim_gm_slot

                claim_gm_slot(assignment)
        client = APIClient(enforce_csrf_checks=csrf)
        self.assertTrue(client.login(username=username, password=self.password))
        if register:
            register_login_session(
                user, client.session.session_key,
                mfa_verified_at=timezone.now() if mfa else None,
            )
        return client, user

    def submit(self, client, **changes):
        payload = {"name": "ABC Trading", "is_customer": True}
        payload.update(changes)
        return client.post(self.url, payload, format="json")

    def financial_counts(self):
        return tuple(model.objects.count() for model in (
            JournalEntry, StockMovement, PartyLedgerAttribution,
        ))

    def test_accountant_creates_dual_role_party_with_audit_and_no_financial_effect(self):
        client, user = self.session_client("party-accountant", "ACCOUNTANT")
        before = self.financial_counts()
        result = self.submit(client, is_supplier=True, name_fa="شرکت نمونه")
        self.assertEqual(result.status_code, 201, result.data)
        party = Party.objects.get(pk=result.data["id"])
        self.assertEqual(set(result.data), {"id"})
        self.assertTrue(party.is_customer and party.is_supplier and party.is_active)
        self.assertEqual(party.name_fa, "شرکت نمونه")
        self.assertEqual(Party.objects.count(), 1)
        self.assertEqual(self.financial_counts(), before)
        self.assertTrue(AuditEvent.objects.filter(
            entity="Party", entity_id=str(party.pk), user=user, action="CREATE",
        ).exists())
        self.assertTrue(verify_audit_chain()["valid"])

    def test_keeper_no_role_anonymous_and_unregistered_session_denied(self):
        keeper, _ = self.session_client("party-keeper", "WAREHOUSE_KEEPER")
        no_role, _ = self.session_client("party-no-role")
        unregistered, _ = self.session_client("party-unregistered", "ACCOUNTANT", register=False)
        before = self.financial_counts()
        for client in (keeper, no_role, unregistered, APIClient()):
            with self.subTest(client=client):
                self.assertEqual(self.submit(client).status_code, 403)
        self.assertEqual(Party.objects.count(), 0)
        self.assertEqual(self.financial_counts(), before)
        self.assertFalse(AuditEvent.objects.filter(entity="Party").exists())

    def test_basic_auth_is_not_accepted_for_new_operation(self):
        self.session_client("party-basic", "ACCOUNTANT")
        token = base64.b64encode(f"party-basic:{self.password}".encode()).decode()
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Basic {token}")
        self.assertEqual(self.submit(client).status_code, 403)
        self.assertEqual(Party.objects.count(), 0)

    @override_settings(ERP_RBAC_ENFORCEMENT=False, ERP_RBAC_ALLOW_AUTHENTICATED_ONLY=True)
    def test_legacy_development_bypass_cannot_create_party(self):
        client, _ = self.session_client("party-dev-bypass", "ACCOUNTANT")
        self.assertEqual(self.submit(client).status_code, 403)
        self.assertEqual(Party.objects.count(), 0)

    def test_invalid_payloads_never_create_party_or_party_audit(self):
        client, _ = self.session_client("party-invalid", "ACCOUNTANT")
        for values in (
            {"name": "   "}, {"name": "x" * 201}, {"phone": 123},
            {"is_customer": "false"}, {"is_customer": False},
            {"is_active": False}, {"balance": "100"}, {"id": 1},
        ):
            with self.subTest(values=values):
                self.assertEqual(self.submit(client, **values).status_code, 400)
        self.assertEqual(Party.objects.count(), 0)
        self.assertFalse(AuditEvent.objects.filter(entity="Party").exists())

    def test_same_name_allowed_by_existing_party_contract(self):
        client, _ = self.session_client("party-same-name", "ACCOUNTANT")
        self.assertEqual(self.submit(client).status_code, 201)
        self.assertEqual(self.submit(client).status_code, 201)
        self.assertEqual(Party.objects.filter(name="ABC Trading").count(), 2)

    def test_service_audit_failure_rolls_back_party(self):
        client, _ = self.session_client("party-audit-failure", "ACCOUNTANT")
        before = self.financial_counts()
        chain_before = verify_audit_chain()
        with patch.object(AuditChainHead, "save", side_effect=RuntimeError("test head save failure")):
            result = self.submit(client)
        self.assertEqual(result.status_code, 500)
        self.assertEqual(Party.objects.count(), 0)
        self.assertEqual(self.financial_counts(), before)
        self.assertFalse(AuditEvent.objects.filter(entity="Party").exists())
        self.assertEqual(verify_audit_chain(), chain_before)
        self.assertEqual(self.submit(client).status_code, 201)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_reads_and_delete_are_not_exposed_in_first_increment(self):
        client, _ = self.session_client("party-methods", "ACCOUNTANT")
        self.assertNotIn(client.get(self.url).status_code, (200, 201))
        self.assertNotIn(client.delete(self.url).status_code, (200, 201, 204))

    def test_required_employee_mfa_cannot_be_bypassed(self):
        client, user = self.session_client("party-mfa", "ACCOUNTANT")
        updater = get_user_model().objects.create_user(username="party-policy-actor")
        SecurityMFARequirement.objects.create(
            user=user, is_required=True, updated_by=updater, reason="test",
        )
        self.assertEqual(self.submit(client).status_code, 403)
        self.assertEqual(Party.objects.count(), 0)

    def test_gm_with_registered_verified_mfa_can_create(self):
        client, _ = self.session_client("party-gm", "GM", mfa=True)
        self.assertEqual(self.submit(client).status_code, 201)

    def test_session_post_requires_csrf(self):
        client, _ = self.session_client("party-csrf", "ACCOUNTANT", csrf=True)
        self.assertEqual(self.submit(client).status_code, 403)
        self.assertEqual(Party.objects.count(), 0)
        result = client.get("/api/v1/security/csrf/")
        self.assertEqual(result.status_code, 200)
        csrf_token = client.cookies["csrftoken"].value
        result = client.post(self.url, {"name": "ABC", "is_supplier": True},
                             format="json", HTTP_X_CSRFTOKEN=csrf_token)
        self.assertEqual(result.status_code, 201, result.data)
