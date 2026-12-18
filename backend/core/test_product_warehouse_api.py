"""Real authenticated API regressions for product privacy and warehouse scope."""
from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounting.coa import seed_chart_of_accounts
from accounting.models import JournalEntry
from categories.models import Category
from currencies.models import Currency
from fiscal_periods.services import close_period, create_period, reopen_period
from goods_in_transit.services import receive_transit, transfer_transit_destination
from inventory.models import StockMovement
from inventory.services import assign_warehouse_account, issue_stock, receive_stock, transfer_stock
from inventory.stock import stock_for
from parties.services import create_party
from party_ledger.models import PartyLedgerAttribution
from products.models import Product
from products.services import create_product
from purchases.models import PurchaseDeliveryMode
from purchases.services import create_purchase, post_purchase
from sales.models import PaymentMode, SalesChannel
from sales.services import create_sale, finalize_sale
from security.audit_chain import verify_audit_chain
from security.models import AuditChainHead, AuditEvent, Permission, Role, UserPermissionOverride, UserRoleAssignment, UserWarehouseScope
from security.session_service import register_login_session
from uom.models import UnitOfMeasure
from warehouses.models import Warehouse


@override_settings(ERP_RBAC_ENFORCEMENT=True)
class ProductWarehouseApiTests(TestCase):
    password = "master-fixture-only"
    minimum = {"id", "code", "name", "name_fa", "primary_uom_id", "secondary_uom_id"}

    def setUp(self):
        self.category = Category.objects.create(name="Fixture category")
        self.unit = UnitOfMeasure.objects.create(name="Fixture unit")

    def client_for(self, name, role):
        user = get_user_model().objects.create_user(username=name, password=self.password)
        assignment = UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code=role))
        if role == "GM":
            from security.gm_slot import claim_gm_slot
            claim_gm_slot(assignment)
        client = APIClient()
        self.assertTrue(client.login(username=name, password=self.password))
        register_login_session(user, client.session.session_key,
                               mfa_verified_at=timezone.now() if role == "GM" else None)
        return client, user

    def grant(self, user, key, effect="ALLOW"):
        return UserPermissionOverride.objects.create(user=user,
            permission=Permission.objects.get(key=key), effect=effect)

    def payload(self, **extra):
        return {"code": "ITEM-01", "name": "Fixture product", "name_fa": "کالا",
                "category": self.category.pk, "primary_uom": self.unit.pk,
                "conversion_factor": "1.2500", "ref_purchase_price": "123.4567",
                "ref_sales_price": "234.5678", "min_stock": "2.125", **extra}

    def seed_product(self):
        from products.services import create_product
        return create_product(**self.payload())

    def financial_counts(self):
        return tuple(model.objects.count() for model in (JournalEntry, StockMovement, PartyLedgerAttribution))

    def test_transit_register_and_receipts_follow_warehouse_scope_and_recorded_quantities(self):
        client, keeper = self.client_for("transit-keeper", "WAREHOUSE_KEEPER")
        first = Warehouse.objects.create(name="First destination")
        second = Warehouse.objects.create(name="Second destination")
        source_scope = UserWarehouseScope.objects.create(user=keeper, warehouse=first)
        seed_chart_of_accounts()
        for warehouse, account in ((first, "1410"), (second, "1420")):
            assign_warehouse_account(warehouse=warehouse, account=account)
        afn = Currency.objects.create(code="AFN", name="Afghani", is_base=True)
        product = self.seed_product()
        supplier = create_party(name="Private transit supplier", is_supplier=True)
        customer = create_party(name="Private transit customer", is_customer=True)
        day = date(2026, 1, 15)
        period = create_period(name="Transit register fixture", start_date=day, end_date=day)
        purchase = create_purchase(supplier=supplier, warehouse=first, currency=afn, purchase_date=day,
                                   delivery_mode=PurchaseDeliveryMode.IN_TRANSIT,
                                   lines=[{"product": product, "quantity": 8, "unit_price": "7.1234"}], user=keeper)
        post_purchase(purchase=purchase, user=keeper)
        lot = purchase.transit_lots.get()
        sale = create_sale(
            customer=customer, sale_date=day, currency=afn, channel=SalesChannel.WHOLESALE,
            payment_mode=PaymentMode.CREDIT, user=keeper,
            lines=[{"product": product, "transit_lot": lot, "unit": self.unit, "quantity": 4, "unit_price": "11"}],
        )
        finalize_sale(sale=sale, user=keeper)
        receive_transit(lot=lot, quantity=3, receipt_date=day, user=keeper, idempotency_key="tr-first")

        first_url = f"/api/v1/warehouses/{first.pk}/transit/"
        second_url = f"/api/v1/warehouses/{second.pk}/transit/"
        response = client.get(first_url, {"q": "کالا", "page_size": 1})
        self.assertEqual(response.status_code, 200, response.data)
        [row] = response.data["results"]
        self.assertEqual(row, {
            "id": lot.pk, "status": "OPEN", "ownership_date": day, "original_quantity": 8, "remaining_quantity": 1,
            "received_here": 3, "code": product.code, "name": product.name, "name_fa": product.name_fa,
            "unit": self.unit.name, "unit_fa": self.unit.name_fa, "can_receive": True,
        })
        self.assertEqual(client.get(first_url, {"status": "CLOSED"}).data["count"], 0)
        self.assertEqual(client.get(first_url, {"q": supplier.name}).data["count"], 0)
        self.assertEqual(client.get(first_url, {"warehouse_id": second.pk}).status_code, 400)
        self.assertEqual(client.get(second_url).status_code, 403)

        transfer_transit_destination(lot=lot, warehouse=second, quantity=1, transfer_date=day,
                                     user=keeper, idempotency_key="tr-redirect")
        receive = receive_transit(lot=lot, quantity=3, receipt_date=day, user=keeper, idempotency_key="tr-second")
        self.assertEqual(client.get(first_url).data["count"], 0)
        self.assertEqual(client.get(f"{first_url}{lot.pk}/receipts/").status_code, 403)
        UserWarehouseScope.objects.create(user=keeper, warehouse=second)
        report = client.get(second_url).data["results"][0]
        self.assertEqual((report["remaining_quantity"], report["received_here"], report["status"]), (0, 3, "OPEN"))
        receipt_url = f"{second_url}{lot.pk}/receipts/"
        self.assertEqual(client.get(receipt_url).data["results"], [{
            "id": receive.pk, "receipt_date": day, "quantity": 3, "company_quantity": 1, "customer_custody_quantity": 2,
        }])
        receive_final = client.post(receipt_url, {"quantity": 2, "receipt_date": day.isoformat()}, format="json",
                                    HTTP_IDEMPOTENCY_KEY="tr-final")
        self.assertEqual(receive_final.status_code, 201, receive_final.data)
        self.assertEqual((receive_final.data["company_quantity"], receive_final.data["customer_custody_quantity"]), (0, 2))
        close_period(period, user=keeper, reason="Test historical receipt access")
        before = self.financial_counts()
        self.assertEqual(client.get(second_url).data["count"], 0)
        self.assertEqual(client.get(second_url, {"status": "CLOSED"}).data["results"][0]["received_here"], 5)
        receipts = client.get(receipt_url, {"page_size": 1}).data
        self.assertEqual((receipts["count"], receipts["results"][0]["customer_custody_quantity"]), (2, 2))
        self.assertEqual(client.head(receipt_url).status_code, 200)
        denied = self.grant(keeper, "warehouses.warehouse.view", "DENY")
        self.assertEqual(client.get(receipt_url).status_code, 403)
        denied.delete()
        source_scope.revoked_at = timezone.now()
        source_scope.save(update_fields=["revoked_at"])
        self.assertEqual(client.get(first_url).status_code, 403)
        self.assertEqual((stock_for(product, first), stock_for(product, second)), (3, 1))
        self.assertEqual(self.financial_counts(), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_product_workflow_decimal_contract_and_no_financial_effect(self):
        client, user = self.client_for("product-accountant", "ACCOUNTANT")
        before = self.financial_counts()
        url = "/api/v1/products/"
        response = client.post(url, self.payload(), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        pk = response.data["id"]
        detail = f"{url}{pk}/"
        listing = client.get(url, {"q": "ITEM-01", "page_size": 1})
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.data["count"], 1)
        self.assertNotIn("ref_purchase_price", listing.data["results"][0])
        row = client.get(detail)
        self.assertEqual(row.status_code, 200)
        self.assertEqual(row.data["ref_purchase_price"], "123.4567")
        self.assertEqual(row.data["conversion_factor"], "1.2500")
        self.assertEqual(client.patch(detail, {"name_fa": "جدید", "ref_sales_price": "345.6789"}, format="json").status_code, 200)
        self.assertEqual(client.post(detail + "active/", {"is_active": False}, format="json").status_code, 200)
        self.assertEqual(client.get(url, {"active": "false"}).data["count"], 1)
        self.assertEqual(client.post(detail + "active/", {"is_active": True}, format="json").status_code, 200)
        self.assertEqual(client.get(detail).data["ref_sales_price"], "345.6789")
        self.assertNotIn(client.delete(detail).status_code, (200, 204))
        self.assertEqual(Product.objects.get(pk=pk).name_fa, "جدید")
        self.assertEqual(AuditEvent.objects.filter(entity="Product", entity_id=str(pk), user=user).count(), 4)
        self.assertEqual(self.financial_counts(), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_product_keeper_projection_mixed_roles_and_edit_deny(self):
        product = self.seed_product()
        url = "/api/v1/products/"
        detail = f"{url}{product.pk}/"
        keeper, user = self.client_for("product-keeper", "WAREHOUSE_KEEPER")
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code="ACCOUNTANT"))
        for response in (keeper.get(url), keeper.get(detail)):
            self.assertEqual(response.status_code, 200)
            row = response.data["results"][0] if "results" in response.data else response.data
            self.assertEqual(set(row), self.minimum)
        empty = keeper.get(url, {"q": "not-present"}).data
        self.assertEqual(empty["results"], [])
        self.assertFalse(empty["can_filter_active"])
        self.assertFalse(empty["can_create"])
        self.assertEqual(keeper.get(url, {"q": "123.4567"}).data["count"], 0)
        self.assertEqual(keeper.get(url, {"active": "true"}).status_code, 400)
        for method, path, body in ((keeper.post, url, self.payload(code="DENIED")),
                                   (keeper.patch, detail, {"ref_purchase_price": "1.0000"}),
                                   (keeper.post, detail+"active/", {"is_active": False})):
            self.assertEqual(method(path, body, format="json").status_code, 403)
        accountant, user = self.client_for("product-viewonly", "ACCOUNTANT")
        self.grant(user, "products.product.edit", "DENY")
        self.assertNotIn("ref_purchase_price", accountant.get(detail).data)
        self.assertEqual(accountant.patch(detail, {"name": "Denied"}, format="json").status_code, 403)
        product.refresh_from_db()
        self.assertEqual(str(product.ref_purchase_price), "123.4567")
        self.assertTrue(product.is_active)

    def test_product_reference_labels_and_independent_controls_follow_live_grants(self):
        self.category.name_fa = "دسته"
        self.category.save(update_fields=["name_fa"])
        client, user = self.client_for("product-capabilities", "ACCOUNTANT")
        url = "/api/v1/products/"
        product = self.seed_product()
        detail_url = f"{url}{product.pk}/"
        listing = client.get(url).data
        row = listing["results"][0]
        self.assertTrue(listing["can_filter_active"])
        self.assertTrue(listing["can_create"])
        self.assertEqual(row["category_label"], {"name": "Fixture category", "name_fa": "دسته"})
        self.assertEqual(row["primary_uom_label"]["name"], self.unit.name)
        self.assertIsNone(row["secondary_uom_label"])
        self.assertTrue(client.get(detail_url).data["can_set_active"])

        self.grant(user, "catalog.uom.view", "DENY")
        self.grant(user, "products.product.create", "DENY")
        self.grant(user, "products.product.edit", "DENY")
        listing = client.get(url).data
        self.assertFalse(listing["can_create"])
        self.assertIn("category_label", listing["results"][0])
        self.assertNotIn("primary_uom_label", listing["results"][0])
        detail = client.get(detail_url).data
        self.assertNotIn("primary_uom_label", detail)
        self.assertNotIn("ref_purchase_price", detail)
        self.assertTrue(detail["can_set_active"])
        self.grant(user, "products.product.deactivate", "DENY")
        self.assertFalse(client.get(detail_url).data["can_set_active"])

    def test_product_strict_inputs_and_transaction_rollback(self):
        client, _ = self.client_for("product-invalid", "ACCOUNTANT")
        product = self.seed_product()
        url = "/api/v1/products/"
        detail = f"{url}{product.pk}/"
        for payload in ([], self.payload(code="OTHER", ref_purchase_price=1.25),
                        self.payload(code="OTHER", primary_uom=True), self.payload(code="OTHER", conversion_factor="0"),
                        self.payload(code="OTHER", category=999999999), self.payload(code="OTHER", min_stock="-1.000"),
                        self.payload(code="OTHER", is_active=False), self.payload(code="OTHER", ref_sales_price="NaN"),
                        self.payload(code="OTHER", ref_sales_price="1.23456"), self.payload()):
            self.assertEqual(client.post(url, payload, format="json").status_code, 400)
        for payload in ({}, {"id": product.pk}, {"is_active": False}, {"code": ""}):
            self.assertEqual(client.patch(detail, payload, format="json").status_code, 400)
        for query in ("q=a&q=b", "page_size=101", "ref_purchase_price=1"):
            self.assertEqual(client.get(url+"?"+query).status_code, 400)
        chain = verify_audit_chain()
        with patch.object(AuditChainHead, "save", side_effect=RuntimeError("test rollback")):
            self.assertEqual(client.post(url, self.payload(code="FAIL"), format="json").status_code, 500)
            self.assertEqual(client.patch(detail, {"name": "FAIL"}, format="json").status_code, 500)
            self.assertEqual(client.post(detail+"active/", {"is_active": False}, format="json").status_code, 500)
        self.assertEqual(Product.objects.count(), 1)
        product.refresh_from_db()
        self.assertEqual(product.name, "Fixture product")
        self.assertTrue(product.is_active)
        self.assertEqual(verify_audit_chain(), chain)

    def test_warehouse_keeper_scope_counts_search_expiry_and_revocation(self):
        url = "/api/v1/warehouses/"
        first = Warehouse.objects.create(name="Assigned")
        other = Warehouse.objects.create(name="Restricted")
        expired = Warehouse.objects.create(name="Expired")
        future = Warehouse.objects.create(name="Future")
        keeper, user = self.client_for("warehouse-keeper", "WAREHOUSE_KEEPER")
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code="ACCOUNTANT"))
        at = timezone.now()
        scope = UserWarehouseScope.objects.create(user=user, warehouse=first)
        UserWarehouseScope.objects.create(user=user, warehouse=expired,
            start_at=at-timedelta(days=2), end_at=at-timedelta(days=1))
        UserWarehouseScope.objects.create(user=user, warehouse=future, start_at=at+timedelta(days=1))
        listing = keeper.get(url)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.data["count"], 1)
        self.assertEqual([row["id"] for row in listing.data["results"]], [first.pk])
        self.assertEqual(keeper.get(url, {"q": "Restricted"}).data["count"], 0)
        for row in (other, expired, future):
            self.assertEqual(keeper.get(f"{url}{row.pk}/").status_code, 403)
        self.assertEqual(keeper.get(f"{url}{first.pk}/").status_code, 200)
        self.grant(user, "warehouses.warehouse.edit")
        self.grant(user, "warehouses.warehouse.create")
        self.grant(user, "warehouses.warehouse.deactivate")
        self.assertFalse(keeper.get(url).data["can_create"])
        keeper_detail = keeper.get(f"{url}{first.pk}/").data
        self.assertFalse(keeper_detail["can_edit"])
        self.assertFalse(keeper_detail["can_set_active"])
        self.assertEqual(keeper.patch(f"{url}{first.pk}/", {"name": "Denied"}, format="json").status_code, 403)
        self.assertEqual(keeper.post(url, {"name": "Denied"}, format="json").status_code, 403)
        self.assertEqual(keeper.post(f"{url}{first.pk}/active/", {"is_active": False}, format="json").status_code, 403)
        scope.revoked_at = timezone.now()
        scope.save(update_fields=["revoked_at"])
        self.assertEqual(keeper.get(url).data["count"], 0)
        self.assertEqual(keeper.get(f"{url}{first.pk}/").status_code, 403)
        self.assertTrue(AuditEvent.objects.filter(action="PERMISSION_DENIED", reason="WAREHOUSE_SCOPE_DENIED").exists())
        self.assertTrue(verify_audit_chain()["valid"])

    def test_warehouse_gm_management_and_accountant_read_only(self):
        gm, user = self.client_for("warehouse-gm", "GM")
        url = "/api/v1/warehouses/"
        before = self.financial_counts()
        response = gm.post(url, {"name": "Warehouse", "name_fa": "گدام"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        pk = response.data["id"]
        detail = f"{url}{pk}/"
        self.assertEqual(gm.patch(detail, {"name": "Renamed"}, format="json").status_code, 200)
        self.assertEqual(gm.post(detail+"active/", {"is_active": False}, format="json").status_code, 200)
        self.assertEqual(gm.post(detail+"active/", {"is_active": True}, format="json").status_code, 200)
        accountant, _ = self.client_for("warehouse-accountant", "ACCOUNTANT")
        accountant_page = accountant.get(url).data
        self.assertEqual(accountant_page["count"], 1)
        self.assertFalse(accountant_page["can_create"])
        accountant_detail = accountant.get(detail).data
        self.assertFalse(accountant_detail["can_edit"])
        self.assertFalse(accountant_detail["can_set_active"])
        self.assertEqual(accountant.patch(detail, {"name": "Denied"}, format="json").status_code, 403)
        self.assertEqual(accountant.post(url, {"name": "Denied"}, format="json").status_code, 403)
        self.assertEqual(accountant.post(detail+"active/", {"is_active": False}, format="json").status_code, 403)
        self.assertNotIn(gm.delete(detail).status_code, (200, 204))
        self.assertEqual(Warehouse.objects.get(pk=pk).name, "Renamed")
        self.assertEqual(self.financial_counts(), before)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_warehouse_stock_and_movements_use_exact_scope_and_physical_quantities(self):
        keeper, user = self.client_for("stock-keeper", "WAREHOUSE_KEEPER")
        first = Warehouse.objects.create(name="Assigned")
        other = Warehouse.objects.create(name="Restricted")
        scope = UserWarehouseScope.objects.create(user=user, warehouse=first)
        afn = Currency.objects.create(code="AFN", name="Afghani", is_base=True)
        product = self.seed_product()
        zero = create_product(**self.payload(code="ZERO", name="Used up"))
        outside = create_product(**self.payload(code="OUTSIDE", name="Restricted product"))
        day = date(2026, 1, 15)
        for item, warehouse, units in ((product, first, 5), (zero, first, 1), (product, other, 99), (outside, other, 9)):
            receive_stock(product=item, warehouse=warehouse, quantity=units, unit_cost="5.4321", currency=afn,
                          movement_date=day, reference="private-ref", description="private-description")
        issue = issue_stock(product=product, warehouse=first, quantity=2,
                            movement_date=date(2026, 1, 16), reference="private-issue")
        issue_stock(product=zero, warehouse=first, quantity=1, movement_date=day, reference="zero-stock")
        before = self.financial_counts()
        detail = f"/api/v1/warehouses/{first.pk}/"
        stock = f"{detail}stock/"
        history = f"{stock}{product.pk}/movements/"
        self.assertTrue(keeper.get(detail).data["can_view_stock"])
        registered = keeper.get(stock)
        self.assertEqual(registered.status_code, 200, registered.data)
        self.assertEqual((registered.data["warehouse_id"], registered.data["count"]), (first.pk, 2))
        item, empty = registered.data["results"]
        self.assertEqual(set(item), {"product_id", "code", "name", "name_fa", "on_hand", "unit", "unit_fa", "can_transfer"})
        self.assertEqual(item["on_hand"], str(stock_for(product, first)))
        self.assertEqual(empty["on_hand"], "0")
        self.assertFalse(item["can_transfer"])
        self.assertFalse(empty["can_transfer"])
        self.assertEqual(keeper.get(stock, {"balance": "nonzero"}).data["count"], 1)
        self.assertEqual(keeper.get(stock, {"q": "کالا", "page_size": 1, "page": 2}).data["results"][0]["code"], "ZERO")
        self.assertEqual(keeper.get(stock, {"q": "OUTSIDE"}).data["count"], 0)
        self.assertEqual(keeper.get(stock + "?warehouse_id=" + str(other.pk)).status_code, 400)
        first_page = keeper.get(history, {"page_size": 1}).data
        self.assertEqual((first_page["product_id"], first_page["count"]), (product.pk, 2))
        first_row, = first_page["results"]
        self.assertEqual(first_row, {"id": issue.pk, "movement_date": issue.movement_date,
                                     "movement_type": "SALES_ISSUE", "quantity": -2})
        receipts = keeper.get(history, {"date_to": "2026-01-15", "movement_type": "PURCHASE_RECEIPT"}).data
        self.assertEqual([row["quantity"] for row in receipts["results"]], [5])
        self.assertEqual(keeper.get(history, {"date_from": "2026-01-17", "date_to": "2026-01-16"}).status_code, 400)
        self.assertEqual(keeper.get(f"{stock}{outside.pk}/movements/").status_code, 403)
        self.assertEqual(keeper.get(f"/api/v1/warehouses/{other.pk}/stock/").status_code, 403)
        self.assertEqual(keeper.post(stock, {}, format="json").status_code, 403)
        self.assertEqual(self.financial_counts(), before)

        accountant, accountant_user = self.client_for("stock-accountant", "ACCOUNTANT")
        self.assertNotIn("can_view_stock", accountant.get(detail).data)
        self.assertEqual(accountant.get(stock).status_code, 403)
        UserWarehouseScope.objects.create(user=accountant_user, warehouse=first)
        self.assertEqual(accountant.get(stock).status_code, 200)
        self.grant(accountant_user, "warehouses.warehouse.view", "DENY")
        self.assertEqual(accountant.get(stock).status_code, 403)
        movement_denial = self.grant(user, "inventory.movement.view", "DENY")
        self.assertNotIn("can_view_stock", keeper.get(detail).data)
        self.assertEqual(keeper.get(history).status_code, 403)
        movement_denial.delete()
        self.assertEqual(keeper.get(history).status_code, 200)
        gm, _ = self.client_for("stock-gm", "GM")
        self.assertEqual(gm.get(f"/api/v1/warehouses/{other.pk}/stock/").data["results"][0]["on_hand"], "99")
        scope.revoked_at = timezone.now()
        scope.save(update_fields=["revoked_at"])
        self.assertEqual(keeper.get(history).status_code, 403)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_transfer_posts_once_with_two_live_warehouse_scopes_and_an_open_period(self):
        client, user = self.client_for("transfer-operator", "WAREHOUSE_KEEPER")
        source = Warehouse.objects.create(name="Source")
        destination = Warehouse.objects.create(name="Destination")
        restricted = Warehouse.objects.create(name="Restricted")
        inactive = Warehouse.objects.create(name="Inactive", is_active=False)
        for warehouse in (source, destination, inactive):
            UserWarehouseScope.objects.create(user=user, warehouse=warehouse)
        seed_chart_of_accounts()
        assign_warehouse_account(warehouse=source, account="1410")
        assign_warehouse_account(warehouse=destination, account="1420")
        afn = Currency.objects.create(code="AFN", name="Afghani", is_base=True)
        product = self.seed_product()
        day = date(2026, 1, 15)
        receive_stock(product=product, warehouse=source, quantity=5, unit_cost="5.4321", currency=afn,
                      movement_date=day, reference="Original receipt")
        url = f"/api/v1/warehouses/{source.pk}/stock/transfers/"
        destinations = client.get(url).data
        self.assertEqual(destinations["results"], [{"id": destination.pk, "name": destination.name, "name_fa": ""}])
        self.assertTrue(client.get(f"/api/v1/warehouses/{source.pk}/stock/").data["results"][0]["can_transfer"])
        self.assertEqual(client.get(url, {"q": "Restricted"}).data["count"], 0)
        params = {"destination_id": destination.pk, "product_id": product.pk, "quantity": 5,
                  "movement_date": day.isoformat(), "reference": "TRF-TEST-1", "reason": "Move for fulfilment"}

        def send(payload=None):
            return client.post(url, payload or params, format="json", HTTP_IDEMPOTENCY_KEY="transfer-once")

        self.assertEqual(send({**params, "destination_id": restricted.pk}).status_code, 403)
        self.assertEqual(send({**params, "destination_id": source.pk}).status_code, 400)
        self.assertEqual(send({**params, "temporary_unit_cost": "1.0000"}).status_code, 400)
        self.assertEqual(send().data["error"]["code"], "warehouse_transfer_period")
        period = create_period(name="Transfer fixture", start_date=day, end_date=day)
        self.assertEqual(send({**params, "quantity": 6}).data["error"]["code"], "warehouse_transfer_unavailable")
        with patch("inventory.services.record_audit_event", side_effect=RuntimeError("transfer audit rollback")):
            client.raise_request_exception = False
            self.assertEqual(send().status_code, 500)
            client.raise_request_exception = True
        self.assertEqual(stock_for(product, source), 5)
        self.assertEqual(stock_for(product, destination), 0)
        self.assertFalse(JournalEntry.objects.exists())
        result = send()
        self.assertEqual(result.status_code, 201, result.data)
        outgoing = StockMovement.objects.get(pk=result.data["id"])
        incoming = StockMovement.objects.get(warehouse=destination, reference=params["reference"])
        self.assertEqual((outgoing.quantity, incoming.quantity), (-5, 5))
        self.assertEqual(outgoing.journal_entry_id, incoming.journal_entry_id)
        self.assertEqual(str(outgoing.journal_entry.lines.get(account__code="1410").credit), "27.16")
        self.assertEqual(str(outgoing.journal_entry.lines.get(account__code="1420").debit), "27.16")
        self.assertEqual(set(result.data), {"id", "reference"})
        close_period(period, user=user, reason="Test an exact retry after the period closed")
        self.assertEqual(send().data, result.data)
        self.assertEqual(send({**params, "reason": "Different payload"}).status_code, 409)
        reopen_period(period, user=user, reason="Test destination authority")
        scope = UserWarehouseScope.objects.get(user=user, warehouse=destination)
        scope.revoked_at = timezone.now()
        scope.save(update_fields=["revoked_at"])
        self.assertEqual(send().status_code, 403)
        self.assertEqual((stock_for(product, source), stock_for(product, destination)), (0, 5))
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertTrue(verify_audit_chain()["valid"])

    def test_transfer_details_follow_the_posted_pair_under_both_warehouse_scopes(self):
        client, user = self.client_for("transfer-reader", "WAREHOUSE_KEEPER")
        source = Warehouse.objects.create(name="Source", name_fa="گدام مبدأ")
        destination = Warehouse.objects.create(name="Destination", name_fa="گدام مقصد")
        unrelated = Warehouse.objects.create(name="Unrelated")
        for warehouse in (source, unrelated):
            UserWarehouseScope.objects.create(user=user, warehouse=warehouse)
        seed_chart_of_accounts()
        assign_warehouse_account(warehouse=source, account="1410")
        assign_warehouse_account(warehouse=destination, account="1420")
        afn = Currency.objects.create(code="AFN", name="Afghani", is_base=True)
        product = self.seed_product()
        day = date(2026, 1, 15)
        period = create_period(name="Transfer history fixture", start_date=day, end_date=day)
        receipt = receive_stock(product=product, warehouse=source, quantity=5, unit_cost="5.4321", currency=afn,
                                movement_date=day, reference="Receipt")
        transfer = {"product": product, "source_warehouse": source, "destination_warehouse": destination,
                    "movement_date": day, "reference": "Repeated reference", "user": user}
        outgoing, incoming = transfer_stock(**transfer, quantity=2, description="Move to destination")
        another, _ = transfer_stock(**transfer, quantity=1, description="Independent transfer")
        close_period(period, user=user, reason="Keep the posted transfer readable after closing")
        before = self.financial_counts()
        source_history = f"/api/v1/warehouses/{source.pk}/stock/{product.pk}/movements/"
        destination_history = f"/api/v1/warehouses/{destination.pk}/stock/{product.pk}/movements/"
        outgoing_url = f"{source_history}{outgoing.pk}/transfer/"
        incoming_url = f"{destination_history}{incoming.pk}/transfer/"

        limited = client.get(source_history, {"movement_type": "TRANSFER_OUT"})
        self.assertEqual(limited.status_code, 200)
        self.assertEqual(set(limited.data["results"][0]), {"id", "movement_type", "movement_date", "quantity"})
        for url in (outgoing_url, incoming_url):
            denied = client.get(url)
            self.assertEqual(denied.status_code, 403)
            self.assertNotContains(denied, destination.name, status_code=403)
            self.assertNotContains(denied, transfer["reference"], status_code=403)

        scope = UserWarehouseScope.objects.create(user=user, warehouse=destination)
        for history, movement, move_type in ((source_history, outgoing, "TRANSFER_OUT"),
                                              (destination_history, incoming, "TRANSFER_IN")):
            rows = client.get(history, {"movement_type": move_type}).data["results"]
            row = next(row for row in rows if row["id"] == movement.pk)
            self.assertTrue(row["can_view_transfer"])
            self.assertNotIn("journal_entry_id", row)
        expected = {
            "product_id": product.pk, "source": {"id": source.pk, "name": source.name, "name_fa": source.name_fa},
            "destination": {"id": destination.pk, "name": destination.name, "name_fa": destination.name_fa},
            "movement_date": day, "quantity": 2, "reference": transfer["reference"], "reason": "Move to destination",
        }
        self.assertEqual(client.get(outgoing_url).data, {**expected, "movement_id": outgoing.pk})
        self.assertEqual(client.get(incoming_url).data, {**expected, "movement_id": incoming.pk})
        self.assertEqual(client.head(incoming_url).status_code, 200)
        self.assertEqual(client.get(f"{source_history}{another.pk}/transfer/").data["quantity"], 1)
        for url in (f"{source_history}{receipt.pk}/transfer/", f"{source_history}{incoming.pk}/transfer/",
                    f"/api/v1/warehouses/{unrelated.pk}/stock/{product.pk}/movements/{outgoing.pk}/transfer/"):
            self.assertEqual(client.get(url).status_code, 403)
        self.assertNotIn(client.post(outgoing_url, {}, format="json").status_code, (200, 201, 204))

        scope.revoked_at = timezone.now()
        scope.save(update_fields=["revoked_at"])
        self.assertEqual(client.get(outgoing_url).status_code, 403)
        self.assertEqual(self.financial_counts(), before)
        self.assertTrue(verify_audit_chain()["valid"])
