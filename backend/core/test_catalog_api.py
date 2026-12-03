"""Both catalog resources run the same real session/HTTP/DB acceptance cases."""
import base64
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounting.models import JournalEntry
from categories.models import Category
from inventory.models import StockMovement
from party_ledger.models import PartyLedgerAttribution
from security.audit_chain import verify_audit_chain
from security.models import AuditChainHead, AuditEvent, Permission, Role, UserPermissionOverride, UserRoleAssignment
from security.session_service import register_login_session
from uom.models import UnitOfMeasure


@override_settings(ERP_RBAC_ENFORCEMENT=True)
class CatalogApiTests(TestCase):
    resources = (("categories", "category", Category), ("uom", "uom", UnitOfMeasure))
    fields = {"id", "name", "name_fa", "is_active"}
    password = "catalog-fixture-only"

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

    def grant(self, user, resource, action, effect="ALLOW"):
        UserPermissionOverride.objects.create(
            user=user, permission=Permission.objects.get(key=f"catalog.{resource}.{action}"),
            effect=effect,
        )

    def financial_counts(self):
        return tuple(m.objects.count() for m in (JournalEntry, StockMovement, PartyLedgerAttribution))

    def test_full_workflow_both_resources_and_no_financial_effect(self):
        client, user = self.client_for("catalog-accountant", "ACCOUNTANT")
        before = self.financial_counts()
        for path, resource, model in self.resources:
            with self.subTest(resource=resource):
                url = f"/api/v1/{path}/"
                first = client.post(url, {"name": "Alpha", "name_fa": "الف"}, format="json")
                self.assertEqual(first.status_code, 201, first.data)
                pk = first.data["id"]
                self.assertEqual(set(first.data), {"id"})
                self.assertEqual(client.post(url, {"name": "Alpha"}, format="json").status_code, 201)
                self.assertEqual(client.post(url, {"name": "Beta"}, format="json").status_code, 201)
                self.assertEqual(model.objects.filter(name="Alpha").count(), 2)
                page = client.get(url, {"q": "Alpha", "page_size": 1})
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.data["count"], 2)
                self.assertTrue(page.data["can_create"])
                self.assertEqual(page.data["results"][0]["id"], pk)
                self.assertEqual(set(page.data["results"][0]), self.fields)
                self.assertNotEqual(client.get(url, {"q": "Alpha", "page_size": 1, "page": 2}).data["results"][0]["id"], pk)
                self.assertEqual(client.get(url, {"q": "الف"}).data["count"], 1)
                detail = f"{url}{pk}/"
                active = detail + "active/"
                details = client.get(detail).data
                self.assertEqual(set(details), self.fields | {"can_edit", "can_set_active"})
                self.assertTrue(details["can_edit"])
                self.assertTrue(details["can_set_active"])
                self.assertEqual(client.patch(detail, {"name_fa": "جدید"}, format="json").status_code, 200)
                self.assertEqual(client.post(active, {"is_active": False, "reason": "fixture"}, format="json").status_code, 200)
                self.assertEqual(client.get(url, {"active": "false"}).data["count"], 1)
                events = AuditEvent.objects.filter(entity=model.__name__, entity_id=str(pk), user=user)
                self.assertEqual(events.count(), 3)
                self.assertEqual(client.post(active, {"is_active": False}, format="json").status_code, 200)
                self.assertEqual(events.count(), 3)
                self.assertEqual(client.post(active, {"is_active": True}, format="json").status_code, 200)
                row = model.objects.get(pk=pk)
                self.assertEqual((row.name, row.name_fa, row.is_active), ("Alpha", "جدید", True))
                self.assertNotIn(client.delete(detail).status_code, (200, 204))
                self.assertEqual(events.count(), 4)
        self.assertEqual(self.financial_counts(), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_denials_basic_unregistered_and_separate_grants(self):
        no_role, user = self.client_for("catalog-limited")
        keeper, _ = self.client_for("catalog-keeper", "WAREHOUSE_KEEPER")
        unregistered, _ = self.client_for("catalog-unregistered", "ACCOUNTANT", register=False)
        basic = APIClient()
        basic.credentials(HTTP_AUTHORIZATION="Basic " + base64.b64encode(
            f"catalog-unregistered:{self.password}".encode()).decode())
        for path, resource, model in self.resources:
            url = f"/api/v1/{path}/"
            row = model.objects.create(name="Existing")
            detail = f"{url}{row.pk}/"
            for client in (APIClient(), keeper, unregistered, basic, no_role):
                self.assertEqual(client.get(url).status_code, 403)
                self.assertEqual(client.get(detail).status_code, 403)
                self.assertEqual(client.post(url, {"name": "Denied"}, format="json").status_code, 403)
                self.assertEqual(client.patch(detail, {"name": "Denied"}, format="json").status_code, 403)
                self.assertEqual(client.post(detail + "active/", {"is_active": False}, format="json").status_code, 403)
            self.grant(user, resource, "view")
            self.assertEqual(no_role.get(url).status_code, 200)
            self.assertEqual(no_role.get(detail).status_code, 200)
            self.assertEqual(no_role.patch(detail, {"name": "Denied"}, format="json").status_code, 403)
            self.assertEqual(no_role.post(detail + "active/", {"is_active": False}, format="json").status_code, 403)
            row.refresh_from_db()
            self.assertEqual((row.name, row.is_active), ("Existing", True))

    def test_validation_rollback_and_audit_integrity(self):
        client, _ = self.client_for("catalog-invalid", "ACCOUNTANT")
        for path, resource, model in self.resources:
            url = f"/api/v1/{path}/"
            row = model.objects.create(name="Existing")
            detail = f"{url}{row.pk}/"
            for payload in ([], {"name": ""}, {"name": 42}, {"name": "x"*201},
                            {"name": "Invalid", "is_active": False}, {"name": "Invalid", "id": 5}):
                self.assertEqual(client.post(url, payload, format="json").status_code, 400)
            for query in ("q=x&q=y", "page=0", "page_size=101", "balance=1"):
                self.assertEqual(client.get(url + "?" + query).status_code, 400)
            for payload in ({}, {"is_active": False}, {"name": ""}, {"name_fa": 5}):
                self.assertEqual(client.patch(detail, payload, format="json").status_code, 400)
            for payload in ({}, {"is_active": "false"}, {"is_active": False, "name": "wrong"}):
                self.assertEqual(client.post(detail + "active/", payload, format="json").status_code, 400)
            chain = verify_audit_chain()
            with patch.object(AuditChainHead, "save", side_effect=RuntimeError("test rollback")):
                self.assertEqual(client.post(url, {"name": "Failed"}, format="json").status_code, 500)
                self.assertEqual(client.patch(detail, {"name": "Failed"}, format="json").status_code, 500)
                self.assertEqual(client.post(detail + "active/", {"is_active": False}, format="json").status_code, 500)
            row.refresh_from_db()
            self.assertEqual(model.objects.count(), 1)
            self.assertEqual((row.name, row.is_active), ("Existing", True))
            self.assertEqual(verify_audit_chain(), chain)

    def test_gm_target_binding_and_csrf(self):
        client, _ = self.client_for("catalog-gm", "GM", csrf=True, mfa=True)
        for path, resource, model in self.resources:
            url = f"/api/v1/{path}/"
            missing = url + "999999999/"
            self.assertEqual(client.get(missing).status_code, 403)
            self.assertEqual(client.post(url, {"name": "Denied"}, format="json").status_code, 403)
            self.assertEqual(client.get("/api/v1/security/csrf/").status_code, 200)
            token = client.cookies["csrftoken"].value
            response = client.post(url, {"name": "GM"}, format="json", HTTP_X_CSRFTOKEN=token)
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(client.patch(missing, {"name": "Missing"}, format="json", HTTP_X_CSRFTOKEN=token).status_code, 403)

    @override_settings(ERP_RBAC_ENFORCEMENT=False, ERP_RBAC_ALLOW_AUTHENTICATED_ONLY=True)
    def test_no_legacy_compatibility_bypass(self):
        client, _ = self.client_for("catalog-bypass", "ACCOUNTANT")
        for path, resource, model in self.resources:
            url = f"/api/v1/{path}/"
            row = model.objects.create(name="Existing")
            self.assertEqual(client.get(url).status_code, 403)
            self.assertEqual(client.post(url, {"name": "Denied"}, format="json").status_code, 403)
            self.assertEqual(client.patch(f"{url}{row.pk}/", {"name": "Denied"}, format="json").status_code, 403)
