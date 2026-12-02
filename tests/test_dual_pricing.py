# -*- coding: utf-8 -*-
import os
import sys
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from app.flask_app import app
from app.database import SessionLocal
from app.models import MenuItem, TableOrder, OrderItem


class DualPricingTestCase(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.created_order_ids = []
        self.created_item_ids = []

    def tearDown(self):
        with SessionLocal() as db:
            if self.created_order_ids:
                db.query(OrderItem).filter(OrderItem.order_id.in_(self.created_order_ids)).delete(synchronize_session=False)
                db.query(TableOrder).filter(TableOrder.id.in_(self.created_order_ids)).delete(synchronize_session=False)
            if self.created_item_ids:
                db.query(MenuItem).filter(MenuItem.id.in_(self.created_item_ids)).delete(synchronize_session=False)
            db.commit()

    def test_01_migration_copied_old_prices_without_data_loss(self):
        with SessionLocal() as db:
            items = db.query(MenuItem).filter(MenuItem.category != "تيك أواي", MenuItem.price > 0).all()
            self.assertGreater(len(items), 0)
            for m in items[:20]:
                self.assertEqual(m.dine_in_price, m.price)
                self.assertGreater(m.takeaway_price, 0.0)

    def test_02_owner_only_dual_price_endpoint(self):
        # Non-owner (cashier) must be blocked with 403
        res_forbidden = self.client.get("/api/owner/dual-prices", headers={"X-User-Role": "cashier"})
        self.assertEqual(res_forbidden.status_code, 403)

        res_post_forbidden = self.client.post(
            "/api/owner/dual-prices",
            headers={"X-User-Role": "cashier"},
            json={"items": [{"id": 1, "dine_in_price": 50, "takeaway_price": 40}]},
        )
        self.assertEqual(res_post_forbidden.status_code, 403)

        # Owner (admin) succeeds
        res_ok = self.client.get("/api/owner/dual-prices", headers={"X-User-Role": "admin"})
        self.assertEqual(res_ok.status_code, 200)
        data = res_ok.get_json()
        self.assertEqual(data["status"], "success")
        self.assertGreater(len(data["items"]), 0)

    def test_03_dual_price_orders_and_historical_preservation_and_reports(self):
        # Create isolated test item with dine_in=60, takeaway=45
        with SessionLocal() as db:
            test_item = MenuItem(
                name="__TEST_LATTE_DUAL__",
                category="الكوفى",
                price=60.0,
                dine_in_price=60.0,
                takeaway_price=45.0,
                cost_price=15.0,
                is_available=True,
            )
            db.add(test_item)
            db.commit()
            db.refresh(test_item)
            item_id = test_item.id
            self.created_item_ids.append(item_id)

        # 1) Place Dine-In order (qty 2 -> 120)
        r_dine = self.client.post(
            "/api/pos/orders",
            json={
                "order_type": "صالة",
                "table_number": 1,
                "items": [{"id": item_id, "name": "__TEST_LATTE_DUAL__", "quantity": 2, "price": 60.0}],
                "payment_method": "كاش",
            },
        )
        self.assertEqual(r_dine.status_code, 200)
        d_dine = r_dine.get_json()
        self.assertEqual(d_dine["grand_total"], 120.0)
        self.created_order_ids.append(d_dine["order_id"])

        # 2) Place Takeaway order (qty 2 -> 90)
        r_tw = self.client.post(
            "/api/pos/orders",
            json={
                "order_type": "تيك أواي",
                "items": [{"id": item_id, "name": "__TEST_LATTE_DUAL__", "quantity": 2, "price": 45.0}],
                "payment_method": "كاش",
            },
        )
        self.assertEqual(r_tw.status_code, 200)
        d_tw = r_tw.get_json()
        self.assertEqual(d_tw["grand_total"], 90.0)
        self.created_order_ids.append(d_tw["order_id"])

        # 3) Owner updates prices later to dine_in=100, takeaway=80
        r_save = self.client.post(
            "/api/owner/dual-prices",
            headers={"X-User-Role": "admin"},
            json={"items": [{"id": item_id, "dine_in_price": 100.0, "takeaway_price": 80.0}]},
        )
        self.assertEqual(r_save.status_code, 200)
        self.assertEqual(r_save.get_json()["updated_count"], 1)

        # 4) Verify old orders kept their exact sale-time prices (120 and 90)
        with SessionLocal() as db:
            old_dine = db.query(TableOrder).filter(TableOrder.id == d_dine["order_id"]).first()
            old_tw = db.query(TableOrder).filter(TableOrder.id == d_tw["order_id"]).first()
            self.assertEqual(old_dine.total_price, 120.0)
            self.assertEqual(old_tw.total_price, 90.0)

            oi_dine = db.query(OrderItem).filter(OrderItem.order_id == d_dine["order_id"]).first()
            oi_tw = db.query(OrderItem).filter(OrderItem.order_id == d_tw["order_id"]).first()
            self.assertEqual(oi_dine.unit_price, 60.0)
            self.assertEqual(oi_dine.price_type, "dine_in")
            self.assertEqual(oi_tw.unit_price, 45.0)
            self.assertEqual(oi_tw.price_type, "takeaway")

        # 5) Verify reports separate dine-in vs takeaway and use actual sale-time prices (120 + 90 = 210, not 200 + 160)
        r_adv = self.client.get("/api/reports/advanced?item_name=__TEST_LATTE_DUAL__")
        self.assertEqual(r_adv.status_code, 200)
        adv = r_adv.get_json()
        self.assertEqual(adv["summary"]["net_sales"], 210.0)
        by_type = {row["order_type"]: row for row in adv["by_type"]}
        self.assertEqual(by_type["صالة"]["total_revenue"], 120.0)
        self.assertEqual(by_type["تيك أواي"]["total_revenue"], 90.0)


if __name__ == "__main__":
    unittest.main()
