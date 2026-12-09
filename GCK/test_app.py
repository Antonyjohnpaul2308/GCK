"""Automated unit & integration tests for Gated Community Kitchen."""

import io
import os
import unittest
from unittest.mock import patch

os.environ["GCK_FORCE_LOCAL_DB"] = "1"

from app import create_app
from db import COLLECTIONS, _mask_mongo_uri, reset_db_manager_for_tests


class GatedCommunityKitchenTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dbm = reset_db_manager_for_tests()
        self.app = create_app(db_manager=self.dbm)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def _login(self, role: str, email: str, flat_no: str, password: str):
        return self.client.post(
            "/api/auth/login",
            json={"role": role, "email": email, "flat_no": flat_no, "password": password},
        )

    def test_01_index_and_backend_sync_served(self) -> None:
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        resp.close()
        self.assertIn("Gated Community Kitchen", body)
        self.assertIn("mainRegisterForm", body)
        self.assertIn("authModeBtn-signup", body)
        self.assertIn('<script src="/backend_sync.js"></script>', body)

        js_resp = self.client.get("/backend_sync.js")
        self.assertEqual(js_resp.status_code, 200)
        js_body = js_resp.get_data(as_text=True)
        js_resp.close()
        self.assertIn("/api/bootstrap", js_body)
        self.assertIn("/api/auth/register", js_body)

    def test_02_health_reports_all_15_collections(self) -> None:
        resp = self.client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["collections_expected"], len(COLLECTIONS))
        self.assertIn("conversations", data["collections"])
        self.assertIn("chat_messages", data["collections"])
        self.assertEqual(set(data["collections"]), set(COLLECTIONS))
        self.assertIn("database_connected", data)
        self.assertIn("database_name", data)
        self.assertIn("database_url", data)
        self.assertEqual(
            _mask_mongo_uri("mongodb+srv://adminUser:superSecret123@cluster0.abc.mongodb.net/gck"),
            "mongodb+srv://adminUser:****@cluster0.abc.mongodb.net/gck",
        )

    def test_03_authentication_and_flat_verification(self) -> None:
        bad_flat = self._login("customer", "ananya@emeraldheights.in", "Z-999", "customer123")
        self.assertEqual(bad_flat.status_code, 401)

        bad_pass = self._login("customer", "ananya@emeraldheights.in", "B-402", "wrongpass")
        self.assertEqual(bad_pass.status_code, 401)

        ok = self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["user"]["role"], "customer")

    def test_04_strict_role_isolation(self) -> None:
        # Unauthenticated sync must fail
        unauth = self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"name": "Test", "price": 50}})
        self.assertEqual(unauth.status_code, 401)

        # Customer cannot publish dishes or view admin analytics
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        forbidden_dish = self.client.post(
            "/api/sync",
            json={"action": "publish_dish", "dish": {"name": "Unauthorized Dish", "price": 100}},
        )
        self.assertEqual(forbidden_dish.status_code, 403)

        forbidden_analytics = self.client.get("/api/analytics")
        self.assertEqual(forbidden_analytics.status_code, 403)

    def test_05_customer_order_deducts_inventory_and_wallet(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        initial_dish = self.dbm.collection("food_items").find_one({"id": 101})
        initial_qty = initial_dish["availableQty"]

        resp = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 101, "qty": 2}],
                "order": {
                    "id": "#GK9901",
                    "chefName": "Priya's Home Kitchen",
                    "pickupFlat": "Flat A-204",
                    "itemsSummary": "2x Homemade Idli Sambar & Chutney",
                    "total": 130,
                    "discount": 0,
                    "paymentMethod": "Wallet",
                    "paymentStatus": "Paid via Wallet",
                    "status": "In Apartment (Delivery)",
                },
            },
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()
        self.assertEqual(data["walletBalance"], 1870)

        updated_dish = self.dbm.collection("food_items").find_one({"id": 101})
        self.assertEqual(updated_dish["availableQty"], initial_qty - 2)
        self.assertIsNotNone(self.dbm.collection("orders").find_one({"id": "#GK9901"}))
        self.assertIsNotNone(self.dbm.collection("payments").find_one({"order_id": "#GK9901"}))

    def test_06_customer_subscription_activation(self) -> None:
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        resp = self.client.post(
            "/api/sync",
            json={
                "action": "activate_subscription",
                "plan": {"id": "sub-weekly", "name": "Weekly Homestyle Lunch Plan", "price": 899},
            },
        )
        self.assertEqual(resp.status_code, 200)
        cust = self.dbm.collection("customers").find_one({"email": "ananya@emeraldheights.in"})
        self.assertEqual(cust["active_subscription"]["id"], "sub-weekly")

    def test_07_chef_publishes_dish_and_updates_order(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        pub = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": 999,
                    "name": "Homemade Pongal & Vada",
                    "category": "Breakfast",
                    "diet": "Veg",
                    "price": 75,
                    "availableQty": 12,
                },
            },
        )
        self.assertEqual(pub.status_code, 201)
        self.assertIsNotNone(self.dbm.collection("food_items").find_one({"id": 999}))
        self.assertIsNotNone(self.dbm.collection("food_inventory").find_one({"dish_id": 999}))

        status_resp = self.client.patch(
            "/api/orders/%23ORD-1003/status",
            json={"status": "Picked from Chef"},
        )
        self.assertEqual(status_resp.status_code, 200)
        self.assertEqual(self.dbm.collection("orders").find_one({"id": "#ORD-1003"})["status"], "Picked from Chef")

    def test_08_delivery_partner_stage_and_online_sync(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("delivery", "arun.delivery@emeraldheights.in", "Ground Floor", "delivery123")
        resp = self.client.post(
            "/api/sync",
            json={
                "action": "update_delivery_state",
                "online": False,
                "stage": 4,
                "orderId": "#GK1025",
                "kpi": {"new_orders": 6, "picked_up": 3, "in_delivery": 3, "completed": 13},
            },
        )
        self.assertEqual(resp.status_code, 200)
        partner = self.dbm.collection("delivery_partners").find_one({"email": "arun.delivery@emeraldheights.in"})
        self.assertFalse(partner["online"])
        self.assertEqual(partner["delivery_stage"], 4)
        self.assertEqual(self.dbm.collection("orders").find_one({"id": "#GK1025"})["status"], "Delivered")

    def test_09_admin_analytics_and_smart_search_parser(self) -> None:
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        analytics = self.client.get("/api/analytics")
        self.assertEqual(analytics.status_code, 200)
        self.assertIn("total_gross_revenue", analytics.get_json()["analytics"])

        search = self.client.post("/api/search/parse", json={"query": "vegetarian breakfast under ₹100"})
        self.assertEqual(search.status_code, 200)
        parsed = search.get_json()
        self.assertEqual(parsed["diet"], "Veg")
        self.assertEqual(parsed["category"], "Breakfast")
        self.assertEqual(parsed["max_price"], 100)

    def test_10_user_registration_for_roles_and_validation(self) -> None:
        # Admin self-registration is unrestricted
        admin_reg = self.client.post(
            "/api/auth/register",
            json={
                "role": "admin",
                "name": "Community Co-Admin",
                "email": "coadmin@emeraldheights.in",
                "block": "Clubhouse",
                "flat_no": "Admin-02",
                "password": "password123",
                "confirm_password": "password123",
            },
        )
        self.assertEqual(admin_reg.status_code, 201)
        self.assertEqual(admin_reg.get_json()["user"]["role"], "admin")
        self.assertEqual(admin_reg.get_json()["walletBalance"], 2000)
        self.client.post("/api/auth/logout")

        # Reject mismatched password
        mismatch = self.client.post(
            "/api/auth/register",
            json={
                "role": "customer",
                "name": "Kavya Menon",
                "email": "kavya@emeraldheights.in",
                "block": "Block C",
                "flat_no": "C-304",
                "password": "password123",
                "confirm_password": "different123",
            },
        )
        self.assertEqual(mismatch.status_code, 400)

        # Successful customer registration
        cust_reg = self.client.post(
            "/api/auth/register",
            json={
                "role": "customer",
                "name": "Kavya Menon",
                "email": "kavya@emeraldheights.in",
                "block": "Block C",
                "flat_no": "C-304",
                "password": "password123",
                "confirm_password": "password123",
            },
        )
        self.assertEqual(cust_reg.status_code, 201)
        self.assertEqual(cust_reg.get_json()["walletBalance"], 2000)
        self.assertIsNotNone(self.dbm.collection("users").find_one({"email": "kavya@emeraldheights.in"}))
        self.assertIsNotNone(self.dbm.collection("customers").find_one({"email": "kavya@emeraldheights.in"}))

        # Duplicate email rejected
        dup_reg = self.client.post(
            "/api/auth/register",
            json={
                "role": "customer",
                "name": "Kavya Duplicate",
                "email": "kavya@emeraldheights.in",
                "block": "Block C",
                "flat_no": "C-304",
                "password": "password123",
                "confirm_password": "password123",
            },
        )
        self.assertEqual(dup_reg.status_code, 409)

        # Logout and log back in with newly registered customer
        self.client.post("/api/auth/logout")
        relogin = self._login("customer", "kavya@emeraldheights.in", "C-304", "password123")
        self.assertEqual(relogin.status_code, 200)
        self.assertEqual(relogin.get_json()["user"]["name"], "Kavya Menon")

    def test_11_chef_and_delivery_registration(self) -> None:
        chef_reg = self.client.post(
            "/api/auth/register",
            json={
                "role": "chef",
                "name": "Lakshmi Iyer",
                "email": "lakshmi.chef@emeraldheights.in",
                "block": "Block D",
                "flat_no": "D-202",
                "kitchen_name": "Lakshmi's Filter Kitchen",
                "password": "chefpass123",
                "confirm_password": "chefpass123",
            },
        )
        self.assertEqual(chef_reg.status_code, 201)
        chef_doc = self.dbm.collection("chefs").find_one({"email": "lakshmi.chef@emeraldheights.in"})
        self.assertIsNotNone(chef_doc)
        self.assertEqual(chef_doc["kitchen_name"], "Lakshmi's Filter Kitchen")

        # Newly registered chef can immediately publish a dish
        dish_resp = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {"id": 888, "name": "Curd Rice & Pickle", "price": 70, "availableQty": 10},
            },
        )
        self.assertEqual(dish_resp.status_code, 201)
        self.assertEqual(dish_resp.get_json()["dish"]["chef"], "Lakshmi's Filter Kitchen")

        # Delivery partner registration
        del_reg = self.client.post(
            "/api/auth/register",
            json={
                "role": "delivery",
                "name": "Vikram",
                "email": "vikram.del@emeraldheights.in",
                "block": "Block B",
                "flat_no": "Gate-2",
                "password": "delpass123",
                "confirm_password": "delpass123",
            },
        )
        self.assertEqual(del_reg.status_code, 201)
        self.assertIsNotNone(self.dbm.collection("delivery_partners").find_one({"email": "vikram.del@emeraldheights.in"}))

    def test_12_chef_inventory_waste_and_customer_review_notifications(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        stock = self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": 101, "availableQty": 25},
        )
        self.assertEqual(stock.status_code, 200)
        self.assertEqual(self.dbm.collection("food_items").find_one({"id": 101})["availableQty"], 25)

        waste = self.client.post(
            "/api/sync",
            json={"action": "log_waste", "dishName": "Idli Batch", "preparedQty": 25, "soldQty": 24},
        )
        self.assertEqual(waste.status_code, 201)
        self.assertEqual(waste.get_json()["record"]["leftover_qty"], 1)

        delete_res = self.client.post("/api/sync", json={"action": "delete_dish", "dishId": 102})
        self.assertEqual(delete_res.status_code, 200)
        self.assertIsNone(self.dbm.collection("food_items").find_one({"id": 102}))

        self.client.post("/api/auth/logout")
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        rev = self.client.post(
            "/api/sync",
            json={"action": "submit_review", "orderId": "#GK1025", "rating": 5, "comment": "Fresh and tasty!"},
        )
        self.assertEqual(rev.status_code, 201)
        self.assertTrue(self.dbm.collection("orders").find_one({"id": "#GK1025"})["reviewed"])

        read_notifs = self.client.post("/api/sync", json={"action": "mark_notifications_read"})
        self.assertEqual(read_notifs.status_code, 200)

    def test_13_delivery_otp_and_unrestricted_admin_controls(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("delivery", "arun.delivery@emeraldheights.in", "Ground Floor", "delivery123")
        bad_otp = self.client.post(
            "/api/sync",
            json={"action": "verify_delivery_otp", "orderId": "#GK1025", "otp": "0000"},
        )
        self.assertEqual(bad_otp.status_code, 400)

        good_otp = self.client.post(
            "/api/sync",
            json={"action": "verify_delivery_otp", "orderId": "#GK1025", "otp": "4821"},
        )
        self.assertEqual(good_otp.status_code, 200)
        self.assertEqual(self.dbm.collection("orders").find_one({"id": "#GK1025"})["status"], "Order Delivered")

        self.client.post("/api/auth/logout")
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")

        # Admin can run every module: overview, create/toggle promo, toggle user, place order, publish dish
        overview = self.client.get("/api/admin/overview")
        self.assertEqual(overview.status_code, 200)
        self.assertGreaterEqual(len(overview.get_json()["users"]), 4)

        promo = self.client.post(
            "/api/admin/promotions",
            json={"title": "Sunday Special", "code": "SUNDAY25", "discount": 25},
        )
        self.assertEqual(promo.status_code, 201)
        promo_id = promo.get_json()["promotion"]["id"]

        toggle_p = self.client.patch(f"/api/admin/promotions/{promo_id}")
        self.assertEqual(toggle_p.status_code, 200)
        self.assertFalse(toggle_p.get_json()["active"])

        toggle_u = self.client.patch("/api/admin/users/toggle", json={"email": "rohan@emeraldheights.in"})
        self.assertEqual(toggle_u.status_code, 200)
        self.assertFalse(toggle_u.get_json()["active"])

        admin_order = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 101, "qty": 1}],
                "order": {"id": "#GK9950", "total": 65, "paymentMethod": "Wallet", "paymentStatus": "Paid via Wallet"},
            },
        )
        self.assertEqual(admin_order.status_code, 201)
        self.assertEqual(admin_order.get_json()["walletBalance"], 1935)

    def test_14_chef_availability_hybrid_waste_prevention_and_insights(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")

        # Chef availability management (available / busy / unavailable)
        avail = self.client.post("/api/sync", json={"action": "update_chef_availability", "status": "busy"})
        self.assertEqual(avail.status_code, 200)
        self.assertEqual(
            self.dbm.collection("chefs").find_one({"email": "priya.chef@emeraldheights.in"})["availability_status"],
            "busy",
        )

        # Hybrid food preparation + zero quantity auto-unavailable
        hybrid_zero = self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": 101, "availableQty": 0, "acceptPreorder": True},
        )
        self.assertEqual(hybrid_zero.status_code, 200)
        self.assertTrue(hybrid_zero.get_json()["available"])

        no_preorder_zero = self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": 101, "availableQty": 0, "acceptPreorder": False},
        )
        self.assertEqual(no_preorder_zero.status_code, 200)
        self.assertFalse(no_preorder_zero.get_json()["available"])
        self.assertFalse(self.dbm.collection("food_items").find_one({"id": 101})["available"])

        # Chef daily earnings & demand prediction
        insights = self.client.get("/api/chef/insights")
        self.assertEqual(insights.status_code, 200)
        ins_data = insights.get_json()
        self.assertEqual(ins_data["availability_status"], "busy")
        self.assertEqual(ins_data["daily_earnings"]["commission_rate_pct"], 10)
        self.assertGreater(len(ins_data["demand_prediction"]), 0)

    def test_15_bulk_order_commission_admin_insights_and_csv_report(self) -> None:
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        bulk = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [],
                "order": {
                    "id": "#BLK2001",
                    "order_type": "bulk",
                    "event_date": "2026-12-20",
                    "chefName": "Priya's Home Kitchen",
                    "itemsSummary": "20x Homemade Idli Sambar & Chutney",
                    "items": [{"id": 101, "name": "Homemade Idli Sambar & Chutney", "qty": 20, "price": 65}],
                    "total": 1170,
                    "paymentMethod": "UPI",
                    "paymentStatus": "Paid via UPI QR",
                },
            },
        )
        self.assertEqual(bulk.status_code, 201)
        order_doc = bulk.get_json()["order"]
        self.assertEqual(order_doc["order_type"], "bulk")
        self.assertEqual(order_doc["platform_commission"], 117)
        self.assertEqual(order_doc["chef_net_earning"], 1053)

        self.client.post("/api/auth/logout")
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")

        insights = self.client.get("/api/admin/insights")
        self.assertEqual(insights.status_code, 200)
        ins = insights.get_json()
        self.assertGreater(ins["revenue_streams"]["commission_revenue"], 0)
        self.assertGreater(ins["revenue_streams"]["bulk_order_revenue"], 0)
        self.assertGreaterEqual(len(ins["best_chefs"]), 1)
        self.assertGreaterEqual(len(ins["inactive_chefs"]), 1)
        self.assertGreaterEqual(len(ins["most_ordered_items"]), 1)
        self.assertIn("wastage_report", ins)
        self.assertIn("satisfaction_report", ins)

        csv_resp = self.client.get("/api/admin/sales-report")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("text/csv", csv_resp.content_type)
        csv_text = csv_resp.get_data(as_text=True)
        csv_resp.close()
        self.assertIn("Platform Commission 10%", csv_text)
        self.assertIn("#BLK2001", csv_text)

    def test_16_dynamic_festivals_11_pages_profile_and_cancel(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        # Verify all 11 dedicated customer pages, uploaded template Petrol Teal/White theme, 4-role login & fixed chatbox
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        for pid in (
            "page-cust-home", "page-cust-menu", "page-cust-search", "page-cust-details",
            "page-cust-cart", "page-cust-offers", "page-cust-checkout", "page-cust-success",
            "page-cust-tracking", "page-cust-orders", "page-cust-profile",
        ):
            self.assertIn(pid, html)
        self.assertIn("#FBFAF6", html)
        self.assertIn("#FFFFFF", html)
        self.assertIn("#1B1F1A", html)
        self.assertIn("#1F4D3A", html)
        self.assertIn("#D9622B", html)
        self.assertIn("#F4B860", html)
        self.assertIn("#E7F0EA", html)
        self.assertNotIn("#0B1F3A", html)
        self.assertNotIn("#176B52", html)
        self.assertNotIn("#C96B45", html)
        self.assertNotIn("#6D1F36", html)
        for pid in ("navCustProfileBtn", "profAvatarImg", "profDietPrefInput", "profSpicePrefInput", "profDeliveryNotesInput", "profTotalSpent", "publicLandingMount", "authModalOverlay", "custHomeEditorialMount"):
            self.assertIn(f'id="{pid}"', html)
        self.assertIn("Bricolage Grotesque", html)
        self.assertIn("Inter", html)
        self.assertIn('id="loginEmail"', html)
        self.assertIn('id="loginPassword"', html)
        self.assertNotIn('id="loginFlatNo"', html)
        for rid in ("roleTab-customer", "roleTab-chef", "roleTab-delivery", "roleTab-admin"):
            self.assertIn(f'id="{rid}"', html)
        for fid in ("gckFloatingChatRoot", "gckFloatingChatBox", "gckChatFabBtn", "adminSidebarNav"):
            self.assertIn(f'id="{fid}"', html)

        # Dynamic festival promotions: expired rejected, active accepted
        active_promos = self.client.get("/api/promotions/active").get_json()["promotions"]
        active_codes = {p["code"] for p in active_promos}
        self.assertIn("WEEKEND10", active_codes)
        self.assertNotIn("EXPIRED30", active_codes)

        bad_coupon = self.client.post("/api/promotions/validate", json={"code": "EXPIRED30"})
        self.assertEqual(bad_coupon.status_code, 404)
        good_coupon = self.client.post("/api/promotions/validate", json={"code": "WEEKEND10"})
        self.assertEqual(good_coupon.status_code, 200)

        # Customer profile update + order placement + cancellation
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        prof = self.client.patch(
            "/api/customer/profile",
            json={
                "name": "Ananya R. Sharma",
                "phone": "+91 99999 88888",
                "block": "Block B",
                "flat_no": "B-402",
                "saved_address": "Tower B, Flat B-402, Near Clubhouse",
                "diet_preference": "Pure Veg",
                "spice_preference": "Mild",
                "delivery_notes": "Ring bell once",
                "wallet_topup": 500,
            },
        )
        self.assertEqual(prof.status_code, 200)
        prof_json = prof.get_json()
        self.assertEqual(prof_json["profile"]["phone"], "+91 99999 88888")
        self.assertEqual(prof_json["profile"]["diet_preference"], "Pure Veg")
        self.assertEqual(prof_json["profile"]["spice_preference"], "Mild")
        self.assertEqual(prof_json["profile"]["delivery_notes"], "Ring bell once")
        self.assertGreaterEqual(prof_json["walletBalance"], 2500)

        placed = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 101, "qty": 1}],
                "order": {"id": "#GK7700", "total": 65, "paymentMethod": "COD", "paymentStatus": "Cash on Delivery"},
            },
        )
        self.assertEqual(placed.status_code, 201)
        self.assertEqual(placed.get_json()["order"]["status"], "Order Placed")

        cancel_res = self.client.post("/api/orders/%23GK7700/cancel")
        self.assertEqual(cancel_res.status_code, 200)
        self.assertEqual(self.dbm.collection("orders").find_one({"id": "#GK7700"})["status"], "Cancelled")

    def test_17_username_login_chef_profile_approve_reject_and_review_reply(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        # Login by username without flat_no (plus login by full name)
        by_user = self.client.post(
            "/api/auth/login",
            json={"role": "chef", "username": "priya", "password": "chef123"},
        )
        self.assertEqual(by_user.status_code, 200)
        self.assertEqual(by_user.get_json()["user"]["username"], "priya")

        # Update chef individual profile picture, specialty & bio
        prof = self.client.post(
            "/api/chef/profile",
            json={
                "name": "Priya R. Iyer",
                "kitchen_name": "Priya's Home Kitchen",
                "specialty": "Authentic Tamil & Homestyle Thalis",
                "bio": "Freshly cooked zero-preservative meals.",
                "profile_pic": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
            },
        )
        self.assertEqual(prof.status_code, 200)
        self.assertTrue(prof.get_json()["chef"]["profile_pic"].startswith("data:image/png;base64,"))

        # Update dish price, maxDailyQty, and explicit available flag
        upd = self.client.post(
            "/api/sync",
            json={
                "action": "update_dish_stock",
                "dishId": 101,
                "price": 75,
                "availableQty": 10,
                "maxDailyQty": 30,
                "available": True,
            },
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.get_json()["price"], 75)
        self.assertEqual(upd.get_json()["maxDailyQty"], 30)

        toggled_off = self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": 101, "available": False},
        )
        self.assertEqual(toggled_off.status_code, 200)
        self.assertFalse(toggled_off.get_json()["available"])

        # Customer places 2 orders -> Chef approves one and rejects the other
        self.client.post("/api/auth/logout")
        by_name = self.client.post(
            "/api/auth/login",
            json={"role": "customer", "username": "Ananya Sharma", "password": "customer123"},
        )
        self.assertEqual(by_name.status_code, 200)
        for oid in ("#GK8801", "#GK8802"):
            r = self.client.post(
                "/api/sync",
                json={
                    "action": "place_order",
                    "cart": [{"id": 102, "qty": 1}],
                    "order": {"id": oid, "chefName": "Priya's Home Kitchen", "total": 85, "paymentMethod": "COD"},
                },
            )
            self.assertEqual(r.status_code, 201)

        self.client.post("/api/auth/logout")
        self.client.post("/api/auth/login", json={"role": "chef", "username": "priya", "password": "chef123"})

        approve = self.client.post(
            "/api/sync",
            json={"action": "chef_order_decision", "orderId": "#GK8801", "decision": "approve"},
        )
        self.assertEqual(approve.status_code, 200)
        self.assertEqual(approve.get_json()["status"], "Order Accepted by Home Chef")

        reject = self.client.post(
            "/api/sync",
            json={"action": "chef_order_decision", "orderId": "#GK8802", "decision": "reject", "reason": "Sold out for today"},
        )
        self.assertEqual(reject.status_code, 200)
        self.assertEqual(reject.get_json()["status"], "Rejected by Home Chef")

        # Chef replies to a customer review
        reply = self.client.post(
            "/api/sync",
            json={"action": "reply_review", "orderId": "#GK1025", "reply": "Thank you Ananya! Glad you enjoyed the idlis."},
        )
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(
            self.dbm.collection("reviews").find_one({"order_id": "#GK1025"})["chef_reply"],
            "Thank you Ananya! Glad you enjoyed the idlis.",
        )

    def test_18_waste_analytics_period_earnings_and_calendar_reports(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        insights = self.client.get("/api/chef/insights")
        self.assertEqual(insights.status_code, 200)
        ins = insights.get_json()
        self.assertIn("weekly_earnings", ins)
        self.assertIn("monthly_earnings", ins)
        self.assertIn("top_revenue_items", ins)
        self.assertIn("waste_summary", ins)
        self.assertGreater(ins["waste_summary"]["total_prepared"], 0)
        self.assertIn("recommended_max_daily_qty", ins["demand_prediction"][0])

        cal_res = self.client.get("/api/reports/calendar?scope=chef")
        self.assertEqual(cal_res.status_code, 200)
        cal_data = cal_res.get_json()
        self.assertGreaterEqual(len(cal_data["days"]), 28)
        self.assertIn("period_summaries", cal_data)
        self.assertGreater(cal_data["period_summaries"]["monthly"]["orders_count"], 0)

        # Verify UI contains the focused Chef order-management dashboard, profile tab & no chef calendar
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        for elem_id in ("chefWasteChart", "chefWasteRatioChart", "chefDemandChart", "topDishesSalesChart", "adminCalendarGrid", "chefOrdersFilterBar", "chef-profile-pane"):
            self.assertIn(elem_id, html)
        self.assertNotIn("chefCalendarGrid", html)
        self.assertNotIn("chef-calendar-pane", html)

    def test_19_delivery_workflow_charges_eta_chat_reviews_and_calendar(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        # 1. Customer places an order & chats with Chef
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        placed = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 101, "qty": 2}],
                "order": {
                    "id": "#GK9980",
                    "chefName": "Priya's Home Kitchen",
                    "total": 130,
                    "paymentMethod": "UPI",
                },
            },
        )
        self.assertEqual(placed.status_code, 201)

        c_chef = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#GK9980", "channel": "customer_chef", "message": "How long for prep?"},
        )
        self.assertEqual(c_chef.status_code, 201)

        # 2. Home Chef approves order, prepares it & replies in chat
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        self.assertEqual(
            self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": "#GK9980", "decision": "approve"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/api/sync", json={"action": "send_chat_message", "orderId": "#GK9980", "channel": "customer_chef", "message": "Cooking fresh now, 10 mins!"}).status_code,
            201,
        )

        # 3. Delivery Partner accepts, updates charges & commission, marks Picked Up with ETA, chats & marks Delivered
        self.client.post("/api/auth/logout")
        self._login("delivery", "arun.delivery@emeraldheights.in", "Ground Floor", "delivery123")

        acc = self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": "#GK9980"})
        self.assertEqual(acc.status_code, 200)
        self.assertEqual(acc.get_json()["order"]["status"], "Delivery Partner Assigned")
        self.assertEqual(acc.get_json()["order"]["deliveryPartner"], "Arun Kumar")

        chg = self.client.post(
            "/api/sync",
            json={"action": "delivery_update_charges", "orderId": "#GK9980", "deliveryCharge": 40, "commissionPct": 75},
        )
        self.assertEqual(chg.status_code, 200)
        self.assertEqual(chg.get_json()["delivery_charge"], 40)
        self.assertEqual(chg.get_json()["delivery_commission"], 30)

        pickup = self.client.post(
            "/api/sync",
            json={"action": "delivery_pickup_order", "orderId": "#GK9980", "etaTime": "7:30 PM"},
        )
        self.assertEqual(pickup.status_code, 200)
        self.assertEqual(pickup.get_json()["order"]["status"], "Picked Up")
        self.assertIn("7:30 PM", pickup.get_json()["estimated_arrival_msg"])

        c_del = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#GK9980", "channel": "customer_delivery", "message": "Picked up! Arriving by 7:30 PM."},
        )
        self.assertEqual(c_del.status_code, 201)

        delivered = self.client.post("/api/sync", json={"action": "delivery_mark_delivered", "orderId": "#GK9980"})
        self.assertEqual(delivered.status_code, 200)
        self.assertEqual(delivered.get_json()["order"]["status"], "Delivered")
        self.assertEqual(delivered.get_json()["delivery_commission"], 30)

        # 4. Delivery Insights & Calendar reports
        del_ins = self.client.get("/api/delivery/insights")
        self.assertEqual(del_ins.status_code, 200)
        di = del_ins.get_json()
        self.assertGreaterEqual(di["daily_earnings"]["total_commission"], 30)
        self.assertGreaterEqual(di["counts"]["delivered"], 1)

        del_cal = self.client.get("/api/reports/calendar?scope=delivery")
        self.assertEqual(del_cal.status_code, 200)
        self.assertGreaterEqual(del_cal.get_json()["period_summaries"]["monthly"]["orders_count"], 1)

        # 5. Customer chats & submits both Food + Delivery review, verified in Admin Insights
        self.client.post("/api/auth/logout")
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        msgs = self.client.get("/api/chat/messages?orderId=%23GK9980")
        self.assertEqual(msgs.status_code, 200)
        self.assertEqual(len(msgs.get_json()["messages"]), 3)

        rev = self.client.post(
            "/api/sync",
            json={
                "action": "submit_review",
                "orderId": "#GK9980",
                "rating": 5,
                "comment": "Delicious idlis!",
                "deliveryRating": 5,
                "deliveryComment": "Fast doorstep dropoff by Arun!",
            },
        )
        self.assertEqual(rev.status_code, 201)
        self.assertEqual(rev.get_json()["review"]["delivery_rating"], 5.0)

        self.client.post("/api/auth/logout")
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        adm = self.client.get("/api/admin/insights").get_json()
        self.assertIn("delivery_performance", adm)
        self.assertGreaterEqual(adm["delivery_performance"]["completed_deliveries"], 1)
        self.assertGreater(adm["delivery_performance"]["total_delivery_commission"], 0)

        # Verify Delivery UI components in HTML
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        for elem_id in ("deliveryOrdersList", "deliveryChargesList", "delChatMessagesList", "deliveryEarningsChart", "deliveryCalendarGrid", "adminDeliveryPerfList"):
            self.assertIn(elem_id, html)

    def test_20_admin_centralized_monitoring_and_rbac(self) -> None:
        # Customer cannot access chef/delivery/admin endpoints
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        self.assertEqual(self.client.get("/api/admin/overview").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/insights").status_code, 403)
        self.assertEqual(self.client.get("/api/chef/insights").status_code, 403)
        self.assertEqual(self.client.get("/api/delivery/insights").status_code, 403)
        self.client.post("/api/auth/logout")

        # Admin logs in using Name + Password on the common login form and accesses all monitoring data
        adm_login = self.client.post(
            "/api/auth/login",
            json={"role": "admin", "username": "Emerald Heights Admin", "password": "Admin@123"},
        )
        self.assertEqual(adm_login.status_code, 200)
        self.assertEqual(adm_login.get_json()["user"]["role"], "admin")

        boot = self.client.get("/api/bootstrap").get_json()
        self.assertIn("customers", boot["adminOverview"])
        self.assertGreaterEqual(len(boot["adminOverview"]["customers"]), 2)
        self.assertGreaterEqual(len(boot["adminOverview"]["chefs"]), 3)
        self.assertGreaterEqual(len(boot["adminOverview"]["deliveryPartners"]), 1)
        self.assertIsNotNone(boot["chefInsights"])
        self.assertIsNotNone(boot["deliveryInsights"])
        self.assertIsNotNone(boot["adminInsights"])

    def test_21_admin_login_session_persistence_logo_and_ai_image_generation(self) -> None:
        # 1. Legacy database missing username fields & missing admin account recovers cleanly
        self.dbm.collection("users").delete_many({"role": "admin"})
        self.dbm.collection("users").update_one(
            {"email": "ananya@emeraldheights.in"},
            {"$set": {"username": None}},
        )
        recovered_app = create_app(db_manager=self.dbm)
        recovered_app.config["TESTING"] = True
        rec_client = recovered_app.test_client()

        bad_login = rec_client.post(
            "/api/auth/login",
            json={"role": "admin", "username": "admin", "password": "wrong-password"},
        )
        self.assertEqual(bad_login.status_code, 401)
        self.assertIn("Invalid password", bad_login.get_json()["error"])

        ok_login = rec_client.post(
            "/api/auth/login",
            json={"role": "admin", "username": "admin", "password": "Admin@123"},
        )
        self.assertEqual(ok_login.status_code, 200)
        self.assertEqual(ok_login.get_json()["user"]["role"], "admin")

        me_res = rec_client.get("/api/auth/me")
        self.assertEqual(me_res.status_code, 200)
        self.assertEqual(me_res.get_json()["user"]["role"], "admin")

        boot_res = rec_client.get("/api/bootstrap")
        self.assertEqual(boot_res.status_code, 200)
        self.assertEqual(boot_res.get_json()["sessionUser"]["role"], "admin")

        out_res = rec_client.post("/api/auth/logout")
        self.assertEqual(out_res.status_code, 200)
        self.assertEqual(rec_client.get("/api/auth/me").status_code, 401)
        self.assertIsNone(rec_client.get("/api/bootstrap").get_json()["sessionUser"])

        # Customer username backfill still works
        cust_ok = rec_client.post(
            "/api/auth/login",
            json={"role": "customer", "username": "ananya", "password": "customer123"},
        )
        self.assertEqual(cust_ok.status_code, 200)

        # 2. Security & official branding assertions in served HTML & JS
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertNotIn("Admin@123", html)
        self.assertNotIn("REALISTIC_FOOD_RULES", html)
        self.assertIn("/static/images/gck-logo.jpg", html)
        self.assertIn("gck-login-photo-panel", html)
        self.assertIn("Homemade Food, Right Around Your Community.", html)
        self.assertIn("#1F4D3A", html)
        self.assertIn("#FFFFFF", html)
        self.assertIn("#1B1F1A", html)
        self.assertIn("#E7F0EA", html)
        self.assertNotIn("#0B1F3A", html)
        self.assertNotIn("#176B52", html)
        for sidebar_id in ("customerSidebarNav", "chefSidebarNav", "deliverySidebarNav", "adminSidebarNav"):
            self.assertIn(f'id="{sidebar_id}"', html)
        self.assertIn('id="toggleLoginPasswordBtn"', html)
        self.assertIn("toggleLoginPasswordVisibility", html)
        self.assertIn('id="loginErrorAlert"', html)
        self.assertIn('id="generateFoodImgBtn"', html)
        self.assertIn('id="dishDescription"', html)

        logo_resp = self.client.get("/static/images/gck-logo.jpg")
        self.assertEqual(logo_resp.status_code, 200)
        logo_resp.close()

        sync_resp = self.client.get("/backend_sync.js")
        sync_js = sync_resp.get_data(as_text=True)
        sync_resp.close()
        self.assertIn("bootstrapFromBackend(true)", sync_js)

        # 3. Chef AI Food Image Generation & Manual Upload + Dish Persistence
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")

        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", "OPENAI_API_KEY": "", "HF_TOKEN": "", "HUGGINGFACE_API_KEY": ""}, clear=False):
            unconfigured = self.client.post(
                "/api/chef/generate-food-image",
                json={"name": "Crispy Rava Masala Dosa", "category": "Breakfast", "diet": "Veg"},
            )
            self.assertEqual(unconfigured.status_code, 503)
            self.assertTrue(unconfigured.get_json()["configuration_required"])

        fake_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
        created_files = []
        try:
            with patch("app._generate_food_image_bytes", return_value=(fake_png, "png", "gemini-imagen-3")):
                gen_res = self.client.post(
                    "/api/chef/generate-food-image",
                    json={"name": "Bisibele Bath", "description": "Hot lentil rice with cashews", "category": "Lunch", "diet": "Veg"},
                )
            self.assertEqual(gen_res.status_code, 200)
            gen_json = gen_res.get_json()
            self.assertTrue(gen_json["image_url"].startswith("/static/uploads/dishes/dish_bisibele-bath_"))
            created_files.append(os.path.join(os.path.dirname(__file__), gen_json["image_url"].lstrip("/")))

            served_img = self.client.get(gen_json["image_url"])
            self.assertEqual(served_img.status_code, 200)
            served_img.close()

            pub_res = self.client.post(
                "/api/sync",
                json={
                    "action": "publish_dish",
                    "dish": {
                        "name": "Bisibele Bath",
                        "description": "Hot lentil rice with cashews",
                        "category": "Lunch",
                        "diet": "Veg",
                        "price": 135,
                        "availableQty": 12,
                        "img": gen_json["image_url"],
                    },
                },
            )
            self.assertEqual(pub_res.status_code, 201)
            self.assertEqual(pub_res.get_json()["dish"]["img"], gen_json["image_url"])

            # Verify persisted dish image reloads cleanly on Customer bootstrap
            self.client.post("/api/auth/logout")
            self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
            reloaded = self.client.get("/api/bootstrap").get_json()["dishes"]
            matched = next((d for d in reloaded if d["name"] == "Bisibele Bath"), None)
            self.assertIsNotNone(matched)
            self.assertEqual(matched["img"], gen_json["image_url"])
            self.assertEqual(matched["description"], "Hot lentil rice with cashews")

            # Verify manual dish image upload works for Chef
            self.client.post("/api/auth/logout")
            self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
            up_res = self.client.post(
                "/api/chef/upload-food-image",
                data={"name": "Mysore Pak", "image": (io.BytesIO(fake_png), "mysore_pak.png")},
                content_type="multipart/form-data",
            )
            self.assertEqual(up_res.status_code, 200)
            up_url = up_res.get_json()["image_url"]
            self.assertTrue(up_url.startswith("/static/uploads/dishes/dish_mysore-pak_"))
            created_files.append(os.path.join(os.path.dirname(__file__), up_url.lstrip("/")))
        finally:
            for fpath in created_files:
                if os.path.exists(fpath):
                    os.remove(fpath)

    def test_22_admin_9_sections_live_analytics_and_chef_subscriptions(self) -> None:
        import hashlib
        import hmac
        from datetime import datetime, timedelta, timezone

        # 1. Verify HTML has all 9 Admin sections, clean sidebar (no duplicate Switch Live Module),
        #    elegant 8-color chart palette, and Home Chef Subscriptions tab/pane
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertNotIn("Switch Live Module", html)
        for sec_id in (
            "admin-sec-overview", "admin-sec-customers", "admin-sec-chefs",
            "admin-sec-delivery", "admin-sec-food", "admin-sec-orders",
            "admin-sec-subscriptions", "admin-sec-revenue", "admin-sec-ratings",
        ):
            self.assertIn(f'id="{sec_id}"', html)
        for col in ("#1F4D3A", "#FBFAF6", "#FFFFFF", "#1B1F1A", "#D9622B", "#F4B860", "#E7F0EA"):
            self.assertIn(col, html)
        for forbidden in ("#0B1F3A", "#1E4E79", "#3B6E9C", "#172B45", "#176B52", "#D5B779", "Luxury Navy", "#0F3D2E"):
            self.assertNotIn(forbidden, html)
        for elem_id in (
            "chef-subscriptions-pane", "tab-chef-subscriptions", "chef-profile-pane",
            "adminSubscriptionsTable", "adminSubPlanConfigForm",
            "adminOverviewAlertsPanel", "adminCustomerSubsTable",
            "adminRevenueLedgerTable", "adminRatingsSummaryBanner",
        ):
            self.assertIn(f'id="{elem_id}"', html)
        self.assertNotIn("chef-calendar-pane", html)

        # 2. Subscription prices start unconfigured (no invented prices) -> checkout blocked until Admin configures prices
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        unconfigured_chk = self.client.post("/api/chef/subscriptions/checkout", json={"package_id": "weekly"})
        self.assertEqual(unconfigured_chk.status_code, 400)
        self.assertTrue(unconfigured_chk.get_json()["price_not_configured"])
        self.client.post("/api/auth/logout")

        # 3. Admin configures Weekly (7d) & Monthly (30d) package prices in MongoDB
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        cfg_res = self.client.post(
            "/api/admin/subscriptions/plans",
            json={"weekly_price": 299, "monthly_price": 999},
        )
        self.assertEqual(cfg_res.status_code, 200)
        plans = {p["package_id"]: p for p in cfg_res.get_json()["plans"]}
        self.assertEqual(plans["weekly"]["price"], 299)
        self.assertEqual(plans["weekly"]["duration_days"], 7)
        self.assertEqual(plans["monthly"]["price"], 999)
        self.assertEqual(plans["monthly"]["duration_days"], 30)
        self.client.post("/api/auth/logout")

        # 4. Home Chef creates Pending Payment subscription & confirms via manual ref (must stay Pending Payment until verified)
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        chk_res = self.client.post("/api/chef/subscriptions/checkout", json={"package_id": "weekly"})
        self.assertEqual(chk_res.status_code, 201)
        sub1 = chk_res.get_json()["subscription"]
        self.assertEqual(sub1["payment_status"], "Pending Payment")
        self.assertEqual(sub1["subscription_status"], "Pending Payment")

        submit_ref = self.client.post(
            "/api/chef/subscriptions/confirm-payment",
            json={"subscription_id": sub1["subscription_id"], "transaction_reference": "UTR99887766"},
        )
        self.assertEqual(submit_ref.status_code, 202)
        self.assertEqual(submit_ref.get_json()["subscription"]["subscription_status"], "Pending Payment")
        self.assertEqual(submit_ref.get_json()["subscription"]["payment_status"], "Pending Payment")

        # 5. Verified Razorpay HMAC signature activates Monthly Plan immediately
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_test_key", "RAZORPAY_KEY_SECRET": "rzp_test_secret"}, clear=False):
            with patch("app._http_json_post", return_value=b'{"id":"order_rzp_123"}'):
                chk_rzp = self.client.post("/api/chef/subscriptions/checkout", json={"package_id": "monthly"})
            self.assertEqual(chk_rzp.status_code, 201)
            sub2 = chk_rzp.get_json()["subscription"]
            self.assertEqual(sub2["gateway_order_id"], "order_rzp_123")

            bad_sig = self.client.post(
                "/api/chef/subscriptions/confirm-payment",
                json={
                    "subscription_id": sub2["subscription_id"],
                    "razorpay_order_id": "order_rzp_123",
                    "razorpay_payment_id": "pay_rzp_999",
                    "razorpay_signature": "invalid-signature",
                },
            )
            self.assertEqual(bad_sig.status_code, 400)

            valid_sig = hmac.new(b"rzp_test_secret", b"order_rzp_123|pay_rzp_999", hashlib.sha256).hexdigest()
            ok_rzp = self.client.post(
                "/api/chef/subscriptions/confirm-payment",
                json={
                    "subscription_id": sub2["subscription_id"],
                    "razorpay_order_id": "order_rzp_123",
                    "razorpay_payment_id": "pay_rzp_999",
                    "razorpay_signature": valid_sig,
                },
            )
            self.assertEqual(ok_rzp.status_code, 200)
            ok_sub2 = ok_rzp.get_json()["subscription"]
            self.assertEqual(ok_sub2["payment_status"], "Paid")
            self.assertEqual(ok_sub2["subscription_status"], "Active")
            self.assertGreaterEqual(ok_sub2["remaining_days"], 29)
        self.client.post("/api/auth/logout")

        # 6. Admin verifies sub1 payment, checks live filtering + live Admin analytics sections
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        ver_res = self.client.post(
            f"/api/admin/subscriptions/{sub1['subscription_id']}/verify-payment",
            json={"decision": "approve"},
        )
        self.assertEqual(ver_res.status_code, 200)
        self.assertEqual(ver_res.get_json()["subscription"]["subscription_status"], "Active")

        # Simulate sub1 approaching expiry (1 day left) -> Expiring Soon + triggers expiry notification
        soon_exp = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.dbm.collection("chef_subscriptions").update_one(
            {"subscription_id": sub1["subscription_id"]},
            {"$set": {"expiry_date": soon_exp, "expiry_notified": False}},
        )

        admin_subs = self.client.get("/api/admin/subscriptions?plan=weekly").get_json()
        self.assertEqual(len(admin_subs["subscriptions"]), 1)
        self.assertEqual(admin_subs["subscriptions"][0]["subscription_status"], "Expiring Soon")
        self.assertEqual(admin_subs["total_revenue"], 1298)  # 299 + 999

        chef_notice = self.dbm.collection("notifications").find_one({
            "recipient_email": "priya.chef@emeraldheights.in",
            "title": "Weekly Plan Expiring Soon",
        })
        self.assertIsNotNone(chef_notice)

        # Verify live Admin analytics payload has all module-wise blocks computed from DB
        insights = self.client.get("/api/admin/insights").get_json()
        for key in (
            "summary", "customer_analytics", "chef_analytics", "delivery_analytics",
            "food_analytics", "order_analytics", "revenue_analytics",
            "subscription_analytics", "ratings_analytics",
        ):
            self.assertIn(key, insights)
        self.assertEqual(insights["subscription_analytics"]["total_revenue"], 1298)
        self.assertEqual(insights["subscription_analytics"]["weekly_count"], 1)
        self.assertEqual(insights["subscription_analytics"]["monthly_count"], 1)
        self.assertIn("details", insights["customer_analytics"])
        self.assertIn("partner_details", insights["delivery_analytics"])
        self.assertIn("avg_order_value", insights["revenue_analytics"])

    def test_23_healthy_food_categories_login_logo_whatsapp_support_and_menu_landing(self):
        self.dbm.seed_legacy_demo_data_for_tests()
        # 1. Verify HTML & JS structure for new enhancements:
        #    - Exact uploaded logo in login panel (no food photo overlay)
        #    - Search bar on top of Food Menu page + Healthy Food 5 categories + Benefits modal
        #    - WhatsApp-style customer support chatbox & direct menu landing redirect
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertIn("gck-login-logo-showcase", html)
        self.assertIn('class="gck-login-logo-img"', html)
        self.assertIn('id="menuSearchInput"', html)
        self.assertIn('id="menuSeasonalBannerMount"', html)
        self.assertIn('id="menuHealthyAnchor"', html)
        self.assertIn('id="healthyBenefitsModal"', html)
        self.assertIn('id="adminSupportChatInbox"', html)
        self.assertIn('id="floatingChatHeaderName"', html)
        self.assertIn('value="customer_support"', html)
        for cat in ("Healthy Breakfast", "Healthy Lunch", "Healthy Drinks", "Protein Snacks", "Protein-Rich Foods"):
            self.assertIn(cat, html)

        sync_resp = self.client.get("/backend_sync.js")
        sync_js = sync_resp.get_data(as_text=True)
        sync_resp.close()
        self.assertIn('navigateCustomerPage("menu")', sync_js)

        # 2. Verify all 5 Healthy Food categories are persisted in DB with nutritional & benefits metadata
        boot_dishes = self.client.get("/api/dishes").get_json()["dishes"]
        healthy = [d for d in boot_dishes if d.get("is_healthy")]
        subcats = {d.get("healthy_subcategory") for d in healthy}
        self.assertEqual(
            subcats,
            {"Healthy Breakfast", "Healthy Lunch", "Healthy Drinks", "Protein Snacks", "Protein-Rich Foods"},
        )
        for hd in healthy:
            self.assertTrue(len(hd.get("ingredients") or []) > 0)
            self.assertTrue(len(hd.get("health_benefits") or []) > 0)
            self.assertIn("protein", hd.get("nutrition") or {})

        # 3. Customer logs in -> adds Healthy Dish (204) to cart -> places order -> Admin & DB reflect order
        self.assertEqual(self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123").status_code, 200)
        cart_res = self.client.post("/api/sync", json={"action": "update_cart", "cart": [{"id": 204, "qty": 1}]})
        self.assertEqual(cart_res.status_code, 200)
        order_res = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 204, "qty": 1}],
                "order": {
                    "id": "#GK9991",
                    "itemsSummary": "Herb-Grilled Chicken & Brown Rice Bowl x 1",
                    "chefName": "Zoya's Spice Box",
                    "total": 210,
                    "paymentMethod": "UPI",
                },
            },
        )
        self.assertEqual(order_res.status_code, 201)

        # 4. Customer sends support message to Admin via WhatsApp-style customer_support channel
        sup_send = self.client.post(
            "/api/sync",
            json={
                "action": "send_chat_message",
                "orderId": "SUPPORT",
                "channel": "customer_support",
                "message": "Hi Support, can I schedule my Healthy Lunch for 1 PM?",
            },
        )
        self.assertEqual(sup_send.status_code, 201)
        self.assertEqual(sup_send.get_json()["chatMessage"]["channel"], "customer_support")
        self.client.post("/api/auth/logout")

        # 5. Admin logs in, sees healthy order and replies to Customer support message
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        adm_boot = self.client.get("/api/bootstrap").get_json()
        self.assertTrue(any(o["id"] == "#GK9991" for o in adm_boot["orders"]))
        adm_reply = self.client.post(
            "/api/sync",
            json={
                "action": "send_chat_message",
                "orderId": "SUPPORT",
                "channel": "customer_support",
                "recipientEmail": "ananya@emeraldheights.in",
                "message": "Yes Ananya, we have scheduled your lunch delivery for 1 PM!",
            },
        )
        self.assertEqual(adm_reply.status_code, 201)

        sup_msgs = self.client.get("/api/chat/messages?channel=customer_support").get_json()["messages"]
        self.assertTrue(any("1 PM" in m["message"] and m["sender_role"] == "admin" for m in sup_msgs))

    def test_24_all_15_scenarios_manual_food_privacy_chat_analytics_feedback(self) -> None:
        # Scenario 1: Fresh app serves the curated 27-item menu & clean UI baselines
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertIn("let dishes = [];", html)
        self.assertIn("let orders = [];", html)
        self.assertIn("let chatMessages = [];", html)
        self.assertIn("chefFoodPerfTableBody", html)
        self.assertIn("chkSpecialInstructions", html)
        self.dbm.collection("food_items").delete_many({})
        self.dbm.collection("food_inventory").delete_many({})
        self.assertEqual(self.client.get("/api/dishes").get_json()["dishes"], [])
        self.assertEqual(self.client.get("/api/bootstrap").get_json()["dishes"], [])

        # Scenario 2 & 3: Chef manually adds Idly (Normal, Published), Veg Meals (Draft/Unpublished), and Millet Pongal (Healthy, Published)
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        idly_res = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": 5001,
                    "name": "Idly",
                    "food_type": "Normal",
                    "category": "Breakfast",
                    "diet": "Veg",
                    "price": 45,
                    "availableQty": 10,
                    "maxDailyQty": 10,
                    "prep_time": "15 mins",
                    "ingredients": ["Rice", "Urad Dal"],
                    "published": True,
                    "acceptPreorder": False,
                },
            },
        )
        self.assertEqual(idly_res.status_code, 201)

        draft_res = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": 5002,
                    "name": "Veg Meals",
                    "food_type": "Normal",
                    "category": "Lunch",
                    "diet": "Veg",
                    "price": 120,
                    "availableQty": 8,
                    "published": False,
                    "acceptPreorder": False,
                },
            },
        )
        self.assertEqual(draft_res.status_code, 201)

        healthy_res = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": 5003,
                    "name": "Millet Pongal",
                    "food_type": "Healthy",
                    "category": "Healthy Breakfast",
                    "diet": "Veg",
                    "price": 80,
                    "availableQty": 5,
                    "maxDailyQty": 5,
                    "ingredients": ["Foxtail Millet", "Moong Dal"],
                    "nutrition": {"calories": "290 kcal", "protein": "11g"},
                    "health_benefits": ["Low glycemic homemade breakfast"],
                    "published": True,
                    "acceptPreorder": False,
                },
            },
        )
        self.assertEqual(healthy_res.status_code, 201)

        # Scenario 7 part A: Chef cannot message Delivery Partner directly
        chef_to_del = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "GENERAL", "channel": "delivery_chef", "message": "Hello delivery"},
        )
        self.assertEqual(chef_to_del.status_code, 403)
        self.client.post("/api/auth/logout")

        # Customer sees ONLY published dishes (Idly & Millet Pongal, NOT unpublished Veg Meals)
        self.assertEqual(self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123").status_code, 200)
        cust_boot = self.client.get("/api/bootstrap").get_json()
        vis_names = {d["name"] for d in cust_boot["dishes"]}
        self.assertEqual(vis_names, {"Idly", "Millet Pongal"})
        # Scenario 14: Customer Profile privacy exposes only name & preferences, never phone/email/flat PII
        self.assertEqual(cust_boot["customerProfile"]["name"], "Ananya Sharma")
        self.assertNotIn("phone", cust_boot["customerProfile"])
        self.assertNotIn("email", cust_boot["customerProfile"])

        # Ordering unpublished Veg Meals fails with 400
        unpub_order = self.client.post(
            "/api/sync",
            json={"action": "place_order", "cart": [{"id": 5002, "qty": 1}], "order": {"id": "#GK5000", "total": 120, "paymentMethod": "UPI"}},
        )
        self.assertEqual(unpub_order.status_code, 400)

        # Scenario 5: Customer A places order for 4x Idly with Special Instructions -> always "Order Placed"
        ord_res = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 5001, "qty": 4}],
                "order": {
                    "id": "#GK5001",
                    "total": 180,
                    "paymentMethod": "UPI",
                    "customerAddress": "Block B, Flat B-402",
                    "special_instructions": "Less spicy chutney please",
                    "status": "Food Ready for Delivery",  # attempt override -> backend must still enforce "Order Placed"!
                },
            },
        )
        self.assertEqual(ord_res.status_code, 201)
        saved_ord = ord_res.get_json()["order"]
        self.assertEqual(saved_ord["status"], "Order Placed")
        self.assertEqual(saved_ord["special_instructions"], "Less spicy chutney please")
        self.assertTrue(bool(saved_ord.get("order_date")) and bool(saved_ord.get("order_time")))

        # Scenario 4: Ordering remaining stock out of range blocked; setting stock to 0 marks unavailable & blocks order
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        zero_res = self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": 5003, "availableQty": 0, "acceptPreorder": False},
        )
        self.assertEqual(zero_res.status_code, 200)
        self.assertFalse(zero_res.get_json()["available"])

        # Scenario 6: Chef manually clicks Accept Order on #GK5001 -> synced across modules
        acc_res = self.client.post(
            "/api/sync",
            json={"action": "chef_order_decision", "orderId": "#GK5001", "decision": "approve"},
        )
        self.assertEqual(acc_res.status_code, 200)
        self.assertEqual(acc_res.get_json()["status"], "Order Accepted by Home Chef")

        # Scenario 11 & 12: Real DB sales % math: 4 sold out of 10 prepared on Idly -> 40.0% Sales, 60.0% Unsold
        chef_ins = self.client.get("/api/chef/insights").get_json()
        idly_perf = next(p for p in chef_ins["food_performance"] if p["dish_name"] == "Idly")
        self.assertEqual(idly_perf["prepared_qty"], 10)
        self.assertEqual(idly_perf["sold_qty"], 4)
        self.assertEqual(idly_perf["remaining_qty"], 6)
        self.assertEqual(idly_perf["sales_pct"], 40.0)
        self.assertEqual(idly_perf["unsold_pct"], 60.0)
        self.assertEqual(idly_perf["performance_status"], "Medium Sales")
        self.client.post("/api/auth/logout")

        # Customer A cannot order zero-stock Millet Pongal
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        zero_ord = self.client.post(
            "/api/sync",
            json={"action": "place_order", "cart": [{"id": 5003, "qty": 1}], "order": {"id": "#GK5002", "total": 80, "paymentMethod": "UPI"}},
        )
        self.assertEqual(zero_ord.status_code, 400)

        # Scenario 8, 9, 10: Customer A vs Customer B Chat Isolation + Display/History clear
        self.client.post("/api/sync", json={"action": "send_chat_message", "orderId": "#GK5001", "channel": "customer_chef", "message": "Secret note from Customer A"})
        # Scenario 13: Separate Chef Food Review vs Delivery Feedback
        rev_res = self.client.post(
            "/api/sync",
            json={
                "action": "submit_review",
                "orderId": "#GK5001",
                "dishName": "Idly",
                "chefName": "Priya's Home Kitchen",
                "rating": 5,
                "foodQualityRating": 5,
                "tasteRating": 5,
                "packagingRating": 4,
                "comment": "Soft homemade idlis!",
                "deliveryRating": 4,
                "deliveryBehaviourRating": 5,
                "deliveryPackagingRating": 4,
                "deliveryComment": "Quick polite doorstep drop.",
            },
        )
        self.assertEqual(rev_res.status_code, 201)
        self.client.post("/api/auth/logout")

        # Register & login Customer B -> Customer B MUST NOT see Customer A's chat messages!
        reg_b = self.client.post(
            "/api/auth/register",
            json={"role": "customer", "name": "Karthik", "email": "karthik@emeraldheights.in", "block": "Block C", "flat_no": "C-102", "password": "user123"},
        )
        self.assertEqual(reg_b.status_code, 201)
        self._login("customer", "karthik@emeraldheights.in", "C-102", "user123")
        self.client.post("/api/sync", json={"action": "send_chat_message", "orderId": "GENERAL", "channel": "customer_chef", "message": "Private hello from Customer B"})
        b_msgs = self.client.get("/api/chat/messages").get_json()["messages"]
        self.assertTrue(any("Customer B" in m["message"] for m in b_msgs))
        self.assertFalse(any("Customer A" in m["message"] for m in b_msgs))
        self.client.post("/api/auth/logout")

        # Delivery Partner can chat with Chef (`delivery_chef`) AND see ONLY delivery feedback
        self._login("delivery", "arun.delivery@emeraldheights.in", "Ground Floor", "delivery123")
        del_to_chef = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#GK5001", "channel": "delivery_chef", "message": "Arriving for pickup at A-204"},
        )
        self.assertEqual(del_to_chef.status_code, 201)
        del_boot = self.client.get("/api/bootstrap").get_json()
        self.assertTrue(all(r.get("delivery_rating") is not None for r in del_boot["reviews"]))
        self.client.post("/api/auth/logout")

        # Scenario 15: Admin Monitoring reflects exact real totals
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        adm_ins = self.client.get("/api/admin/insights").get_json()
        self.assertEqual(adm_ins["summary"]["total_orders"], 1)
        self.assertEqual(adm_ins["summary"]["accepted_orders"], 1)
        self.assertEqual(adm_ins["summary"]["published_dishes"], 2)
        self.assertEqual(adm_ins["summary"]["unpublished_dishes"], 1)
        self.assertEqual(adm_ins["summary"]["healthy_dishes_count"], 1)
        self.assertEqual(adm_ins["summary"]["normal_dishes_count"], 2)

    def test_25_final_modifications_ai_dish_images_chat_peer_avatar_and_large_login_logo(self) -> None:
        # 1. Verify larger login logo CSS/HTML and confirmation-gated AI image flow
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertIn("width: 390px;", html)
        self.assertIn("/static/images/gck-logo.jpg", html)
        self.assertIn('id="floatingChatBrandTitle"', html)
        self.assertIn('id="chefPublishConfirmBar"', html)
        self.assertIn('id="confirmPublishDishBtn"', html)
        self.assertIn('id="chefChatPeerAvatar"', html)
        self.assertIn('id="delChatPeerAvatar"', html)
        self.dbm.collection("food_items").delete_many({})
        self.dbm.collection("food_inventory").delete_many({})
        self.assertEqual(self.client.get("/api/dishes").get_json()["dishes"], [])

        sync_resp = self.client.get("/backend_sync.js")
        sync_js = sync_resp.get_data(as_text=True)
        sync_resp.close()
        self.assertIn("generateDishImageFromAI(false)", sync_js)
        self.assertIn("chatCustomerPeers", sync_js)

        # 2. Customer updates profile picture & login still preserves auth & redirects cleanly
        self.assertEqual(self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123").status_code, 200)
        pic_url = "/static/uploads/dishes/ananya-avatar.png"
        prof = self.client.patch("/api/customer/profile", json={"name": "Ananya Sharma", "profile_picture": pic_url})
        self.assertEqual(prof.status_code, 200)
        c_boot = self.client.get("/api/bootstrap").get_json()
        self.assertEqual(c_boot["customerProfile"]["name"], "Ananya Sharma")
        self.assertEqual(c_boot["customerProfile"]["profile_picture"], pic_url)
        self.assertEqual(c_boot["chatCustomerPeers"], {})

        # Customer sends chat message for Chef & Delivery Partner
        self.client.post("/api/sync", json={"action": "send_chat_message", "orderId": "GENERAL", "channel": "customer_chef", "message": "Hi Chef, please add less oil."})
        self.client.post("/api/auth/logout")

        # 3. Chef logs in: sees Ananya's actual name & profile picture in chatCustomerPeers & chatMessages
        self.assertEqual(self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123").status_code, 200)
        chef_boot = self.client.get("/api/bootstrap").get_json()
        self.assertEqual(chef_boot["chatCustomerPeers"]["ananya@emeraldheights.in"]["name"], "Ananya Sharma")
        self.assertEqual(chef_boot["chatCustomerPeers"]["ananya@emeraldheights.in"]["profile_picture"], pic_url)
        chef_msg = next(m for m in chef_boot["chatMessages"] if "less oil" in m["message"])
        self.assertEqual(chef_msg["customer_name"], "Ananya Sharma")
        self.assertEqual(chef_msg["customer_avatar"], pic_url)

        # 4. Chef generates realistic images for Idly and Dosai (plus Regenerate), then explicitly publishes them
        fake_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
        created_files = []
        try:
            with patch("app._generate_food_image_bytes", return_value=(fake_png, "png", "gemini-imagen-3")):
                idly_img_res = self.client.post("/api/chef/generate-food-image", json={"name": "Idly", "category": "Breakfast", "diet": "Veg"})
                dosai_img_res = self.client.post("/api/chef/generate-food-image", json={"name": "Dosai", "category": "Breakfast", "diet": "Veg"})
                regen_dosai_res = self.client.post("/api/chef/generate-food-image", json={"name": "Dosai", "category": "Breakfast", "diet": "Veg", "regenerate": True})
            self.assertEqual(idly_img_res.status_code, 200)
            self.assertEqual(dosai_img_res.status_code, 200)
            self.assertEqual(regen_dosai_res.status_code, 200)
            idly_url = idly_img_res.get_json()["image_url"]
            dosai_url = regen_dosai_res.get_json()["image_url"]
            self.assertIn("dish_idly_", idly_url)
            self.assertIn("dish_dosai_", dosai_url)
            self.assertNotEqual(dosai_img_res.get_json()["image_url"], dosai_url)
            created_files.extend([
                os.path.join(os.path.dirname(__file__), idly_url.lstrip("/")),
                os.path.join(os.path.dirname(__file__), dosai_img_res.get_json()["image_url"].lstrip("/")),
                os.path.join(os.path.dirname(__file__), dosai_url.lstrip("/")),
            ])

            # Confirm & publish Idly (published=True) and leave Dosai as draft (published=False)
            self.assertEqual(self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"id": 6001, "name": "Idly", "category": "Breakfast", "food_type": "Normal", "diet": "Veg", "price": 50, "availableQty": 10, "published": True, "img": idly_url}}).status_code, 201)
            self.assertEqual(self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"id": 6002, "name": "Dosai", "category": "Breakfast", "food_type": "Normal", "diet": "Veg", "price": 70, "availableQty": 8, "published": False, "img": dosai_url}}).status_code, 201)
            self.client.post("/api/auth/logout")

            # Customer sees ONLY confirmed published Idly with its generated image, NOT draft Dosai
            cust_dishes = self.client.get("/api/dishes").get_json()["dishes"]
            self.assertEqual([d["name"] for d in cust_dishes], ["Idly"])
            self.assertEqual(cust_dishes[0]["img"], idly_url)
        finally:
            for fp in created_files:
                if os.path.exists(fp):
                    os.remove(fp)

    def test_26_curated_27_menu_categories_auto_mapping_and_realistic_images(self) -> None:
        # 1. Verify exact 27 curated dishes on default startup (no additional dishes beyond the list)
        dishes = self.client.get("/api/dishes").get_json()["dishes"]
        self.assertEqual(len(dishes), 27)

        expected = {
            ("Normal Foods", "Breakfast"): {"Idly", "Dosai", "Poori", "Chapathi", "Pongal"},
            ("Normal Foods", "Lunch"): {"Veg Meals", "Non-Veg Meals", "Lemon Rice", "Tomato Rice", "Curd Rice", "Chicken Biryani", "Mutton Biryani"},
            ("Normal Foods", "Dinner"): {"Parotta"},
            ("Normal Foods", "Snacks"): {"Samosa", "Veg Puffs", "Egg Puffs"},
            ("Healthy Foods", "Healthy Foods"): {"Ragi Idly", "Oats Idly", "Millet Dosa", "Wheat Dosa", "Chickpea Salad", "Sprouts Salad", "Ragi Cookies", "Sprouts Chaat"},
            ("Healthy Drinks", "Healthy Drinks"): {"ABC Juice (Apple, Beetroot, Carrot)", "Lemon Juice", "Buttermilk"},
        }
        grouped = {}
        img_paths = set()
        for d in dishes:
            key = (d.get("food_type"), d.get("category"))
            grouped.setdefault(key, set()).add(d["name"])
            img_url = d.get("img", "")
            self.assertTrue(img_url.startswith("/static/images/menu/"), f"Expected local menu image for {d['name']}, got {img_url}")
            img_paths.add(img_url)
            abs_img = os.path.join(os.path.dirname(__file__), img_url.lstrip("/"))
            self.assertTrue(os.path.exists(abs_img), f"Missing image file {abs_img}")
            if d.get("food_type") in ("Healthy Foods", "Healthy Drinks"):
                self.assertTrue(len(d.get("health_benefits") or []) >= 1, f"Missing health benefits for {d['name']}")

        self.assertEqual(grouped, expected)
        self.assertEqual(len(img_paths), 27)

        # 2. Verify automatic category mapping when Chef submits dishes under mismatched category fields
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        p1 = self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"id": 7001, "name": "Parotta", "food_type": "Normal", "category": "Breakfast", "price": 75, "availableQty": 5}}).get_json()["dish"]
        p2 = self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"id": 7002, "name": "Sprouts Salad", "food_type": "Normal", "category": "Lunch", "price": 90, "availableQty": 5}}).get_json()["dish"]
        p3 = self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"id": 7003, "name": "ABC Juice", "food_type": "Normal", "category": "Snacks", "price": 90, "availableQty": 5}}).get_json()["dish"]
        self.assertEqual((p1["food_type"], p1["category"]), ("Normal Foods", "Dinner"))
        self.assertEqual((p2["food_type"], p2["category"]), ("Healthy Foods", "Healthy Foods"))
        self.assertEqual((p3["food_type"], p3["category"]), ("Healthy Drinks", "Healthy Drinks"))

        # 3. Verify Customer Menu UI renders all 3 main sections & automatic category mapping
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertIn("Normal Foods", html)
        self.assertIn("Healthy Foods", html)
        self.assertIn('id="menuHealthyDrinksAnchor"', html)
        self.assertIn('id="healthyDrinksGrid"', html)
        self.assertIn("resolveDishCategoryMeta", html)

    def test_27_order_cart_nav_private_chef_chat_timestamps_and_persistent_avatars(self) -> None:
        # 1. Verify realistic human avatar files exist and are served
        for fname in ("female_1.jpg", "female_2.jpg", "female_3.jpg", "male_1.jpg", "male_2.jpg", "male_3.jpg"):
            fpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "images", "avatars", fname)
            self.assertTrue(os.path.isfile(fpath), f"Missing portrait file: {fpath}")
            self.assertGreater(os.path.getsize(fpath), 5000, f"Portrait too small: {fname}")
            resp = self.client.get(f"/static/images/avatars/{fname}")
            self.assertEqual(resp.status_code, 200)
            resp.close()

        # 2. Verify UI elements: separate Orders & Cart buttons, Cart navigation on addToCartOnly, avatars, chat date/time & transitions
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        for token in (
            'id="navOrdersBtn"',
            'id="navOrdersCount"',
            'id="navCartBtn"',
            'id="navProfileAvatar"',
            'id="delHeaderAvatar"',
            'id="floatingChatChefSelect"',
            'class="nc-wa-date-divider"',
            "nc-icon-pop",
            "formatChatDateTime",
            "navigateCustomerPage(\"cart\")",
        ):
            self.assertIn(token, html)

        # 3. Verify gender-matched realistic human portrait assignment & persistence across re-login
        c_login = self.client.post("/api/auth/login", json={"role": "customer", "username": "ananya", "password": "customer123"})
        self.assertEqual(c_login.status_code, 200)
        ananya_pic = c_login.get_json()["user"]["profile_picture"]
        self.assertIn("/static/images/avatars/female_", ananya_pic)

        c_login_2 = self.client.post("/api/auth/login", json={"role": "customer", "username": "ananya", "password": "customer123"})
        self.assertEqual(c_login_2.get_json()["user"]["profile_picture"], ananya_pic)

        # Send 1-to-1 private messages to two different Home Chefs (Priya & Zoya)
        m1 = self.client.post("/api/sync", json={
            "action": "send_chat_message",
            "orderId": "GENERAL",
            "channel": "customer_chef",
            "chefEmail": "priya.chef@emeraldheights.in",
            "chefName": "Priya's Home Kitchen",
            "message": "Private note strictly for Priya Kitchen",
        })
        self.assertEqual(m1.status_code, 201)
        m1_doc = m1.get_json()["chatMessage"]
        self.assertEqual(m1_doc["sender_avatar"], ananya_pic)
        self.assertTrue(bool(m1_doc.get("created_at")))

        m2 = self.client.post("/api/sync", json={
            "action": "send_chat_message",
            "orderId": "GENERAL",
            "channel": "customer_chef",
            "chefEmail": "zoya.chef@emeraldheights.in",
            "chefName": "Zoya's Spice Box",
            "message": "Private note strictly for Zoya Kitchen",
        })
        self.assertEqual(m2.status_code, 201)

        # Customer filtering by chefEmail isolates Priya vs Zoya history cleanly
        priya_thread = self.client.get("/api/chat/messages?channel=customer_chef&chefEmail=priya.chef@emeraldheights.in").get_json()["messages"]
        self.assertTrue(any("strictly for Priya Kitchen" in m["message"] for m in priya_thread))
        self.assertFalse(any("strictly for Zoya Kitchen" in m["message"] for m in priya_thread))

        # Chef Priya login -> consistent female portrait & strict 1-to-1 isolation
        p_login = self.client.post("/api/auth/login", json={"role": "chef", "username": "priya", "password": "chef123"})
        self.assertEqual(p_login.status_code, 200)
        self.assertIn("/static/images/avatars/female_", p_login.get_json()["user"]["profile_picture"])
        p_msgs = self.client.get("/api/chat/messages").get_json()["messages"]
        self.assertTrue(any("strictly for Priya Kitchen" in m["message"] for m in p_msgs))
        self.assertFalse(any("strictly for Zoya Kitchen" in m["message"] for m in p_msgs))

        # Chef Zoya login -> consistent female portrait & strict 1-to-1 isolation
        z_login = self.client.post("/api/auth/login", json={"role": "chef", "username": "zoya", "password": "chef123"})
        self.assertEqual(z_login.status_code, 200)
        z_msgs = self.client.get("/api/chat/messages").get_json()["messages"]
        self.assertTrue(any("strictly for Zoya Kitchen" in m["message"] for m in z_msgs))
        self.assertFalse(any("strictly for Priya Kitchen" in m["message"] for m in z_msgs))

        # Delivery Partner Arun login -> male portrait & no visibility of customer_chef chat
        d_login = self.client.post("/api/auth/login", json={"role": "delivery", "username": "arun", "password": "delivery123"})
        self.assertEqual(d_login.status_code, 200)
        d_avatar = d_login.get_json()["user"]["profile_picture"]
        self.assertIn("/static/images/avatars/male_", d_avatar)
        d_boot = self.client.get("/api/bootstrap").get_json()
        self.assertEqual(d_boot["deliveryState"]["partnerAvatar"], d_avatar)
        self.assertFalse(any(m.get("channel") == "customer_chef" for m in d_boot["chatMessages"]))

        # Another Customer (Rohan) -> male portrait & zero access to Ananya's messages
        r_login = self.client.post("/api/auth/login", json={"role": "customer", "username": "rohan", "password": "customer123"})
        self.assertEqual(r_login.status_code, 200)
        self.assertIn("/static/images/avatars/male_", r_login.get_json()["user"]["profile_picture"])
        r_msgs = self.client.get("/api/chat/messages").get_json()["messages"]
        self.assertFalse(any("strictly for Priya Kitchen" in m["message"] or "strictly for Zoya Kitchen" in m["message"] for m in r_msgs))

    def test_28_centralized_menu_order_conversations_rbac_and_admin_monitor(self) -> None:
        # 1. Verify UI has explicit 'My Orders' label, Drinks filter, Chef dispatch chat, and Admin monitor
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        for token in (
            ">My Orders<",
            'data-cat="Drinks"',
            'id="chefChatChannelSelect"',
            'id="adminConversationsMonitorList"',
            'month: "long"',
        ):
            self.assertIn(token, html)

        # 2. Chef Zoya adds a brand new Normal Drink / dish -> appears immediately in Customer menu
        z_login = self.client.post("/api/auth/login", json={"role": "chef", "username": "zoya", "password": "chef123"})
        self.assertEqual(z_login.status_code, 200)
        new_dish_id = 7781
        pub_res = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": new_dish_id,
                    "name": "Zoya Rose Falooda",
                    "description": "Chilled rose milk falooda with basil seeds",
                    "food_type": "Normal",
                    "category": "Drinks",
                    "diet": "Veg",
                    "price": 110,
                    "availableQty": 8,
                    "published": True,
                    "img": "/static/images/menu/buttermilk.jpg",
                },
            },
        )
        self.assertEqual(pub_res.status_code, 201)
        self.assertEqual(pub_res.get_json()["dish"]["category"], "Drinks")

        # Chef marks another dish unavailable cleanly & verified blocked later
        unavail_dish_id = 7782
        self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": unavail_dish_id,
                    "name": "Sold Out Halwa",
                    "food_type": "Normal",
                    "category": "Snacks",
                    "diet": "Veg",
                    "price": 90,
                    "availableQty": 3,
                    "published": True,
                    "img": "/static/images/menu/samosa.jpg",
                },
            },
        )
        self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": unavail_dish_id, "availableQty": 0, "available": False, "acceptPreorder": False},
        )
        self.client.post("/api/auth/logout")

        # 3. Customer Ananya sees newly added Zoya Rose Falooda in menu, cannot order unavailable dish, places valid order
        a_login = self.client.post("/api/auth/login", json={"role": "customer", "username": "ananya", "password": "customer123"})
        self.assertEqual(a_login.status_code, 200)
        ananya_uid = a_login.get_json()["user"]["user_id"]
        self.assertTrue(ananya_uid.startswith("USR-"))
        boot = self.client.get("/api/bootstrap").get_json()
        self.assertTrue(any(d["id"] == new_dish_id for d in boot["dishes"]))

        bad_ord = self.client.post(
            "/api/sync",
            json={"action": "place_order", "cart": [{"id": unavail_dish_id, "qty": 1}], "order": {"id": "#ORD-BAD", "total": 90, "paymentMethod": "UPI"}},
        )
        self.assertEqual(bad_ord.status_code, 400)

        ord_res = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": new_dish_id, "qty": 2}],
                "order": {"id": "#ORD7781", "total": 220, "paymentMethod": "UPI"},
            },
        )
        self.assertEqual(ord_res.status_code, 201)
        ord_body = ord_res.get_json()
        self.assertEqual(ord_body["order"]["items"][0]["img"], "/static/images/menu/buttermilk.jpg")
        self.assertEqual(ord_body["order"]["items"][0]["subtotal"], 220)
        self.assertEqual(ord_body["conversation"]["order_id"], "#ORD7781")
        self.assertEqual(ord_body["conversation"]["channel"], "customer_chef")

        # Customer sends order-linked chat to Zoya -> saves sender_id, receiver_id, message_date, message_time
        msg_res = self.client.post(
            "/api/sync",
            json={
                "action": "send_chat_message",
                "orderId": "#ORD7781",
                "channel": "customer_chef",
                "message": "Hi Zoya, please pack chilled separately.",
            },
        )
        self.assertEqual(msg_res.status_code, 201)
        chat_doc = msg_res.get_json()["chatMessage"]
        self.assertEqual(chat_doc["sender_id"], ananya_uid)
        self.assertTrue(chat_doc["receiver_id"].startswith("USR-"))
        self.assertEqual(chat_doc["chef_email"], "zoya.chef@emeraldheights.in")
        self.assertTrue(bool(chat_doc.get("message_date")))
        self.assertTrue(bool(chat_doc.get("message_time")))

        # 4. Strict RBAC: unrelated Chef Priya & unrelated Customer Rohan CANNOT access #ORD7781 chat
        self.client.post("/api/auth/login", json={"role": "chef", "username": "priya", "password": "chef123"})
        priya_convs = self.client.get("/api/conversations").get_json()["conversations"]
        self.assertFalse(any(c["order_id"] == "#ORD7781" for c in priya_convs))
        priya_intrude = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#ORD7781", "channel": "customer_chef", "message": "Snooping"},
        )
        self.assertEqual(priya_intrude.status_code, 403)

        self.client.post("/api/auth/login", json={"role": "customer", "username": "rohan", "password": "customer123"})
        rohan_intrude = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#ORD7781", "channel": "customer_chef", "message": "Snooping"},
        )
        self.assertEqual(rohan_intrude.status_code, 403)

        # 5. Chef Zoya approves & chats; Delivery Arun accepts delivery -> enables customer_delivery & delivery_chef
        self.client.post("/api/auth/login", json={"role": "chef", "username": "zoya", "password": "chef123"})
        self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": "#ORD7781", "decision": "approve"})
        z_convs = self.client.get("/api/conversations").get_json()["conversations"]
        self.assertTrue(any(c["order_id"] == "#ORD7781" and c["channel"] == "customer_chef" for c in z_convs))

        self.client.post("/api/auth/login", json={"role": "delivery", "username": "arun", "password": "delivery123"})
        del_acc = self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": "#ORD7781"})
        self.assertEqual(del_acc.status_code, 200)
        arun_convs = self.client.get("/api/conversations").get_json()["conversations"]
        arun_channels = {(c["order_id"], c["channel"]) for c in arun_convs}
        self.assertIn(("#ORD7781", "customer_delivery"), arun_channels)
        self.assertIn(("#ORD7781", "delivery_chef"), arun_channels)
        d2c = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#ORD7781", "channel": "customer_delivery", "message": "On the way to B-402!"},
        )
        self.assertEqual(d2c.status_code, 201)

        # Chef Zoya can now message Assigned Delivery Partner on #ORD7781 (`delivery_chef`)
        self.client.post("/api/auth/login", json={"role": "chef", "username": "zoya", "password": "chef123"})
        c2d = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#ORD7781", "channel": "delivery_chef", "message": "Package ready at B-305 door."},
        )
        self.assertEqual(c2d.status_code, 201)

        # Another Delivery Partner CANNOT access Arun's assigned order conversation!
        self.client.post(
            "/api/auth/register",
            json={"role": "delivery", "name": "Vikram Rao", "email": "vikram.del@emeraldheights.in", "block": "Block C", "flat_no": "Ground-02", "password": "user123"},
        )
        v_convs = self.client.get("/api/conversations").get_json()["conversations"]
        self.assertFalse(any(c["order_id"] == "#ORD7781" for c in v_convs))
        v_intrude = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#ORD7781", "channel": "customer_delivery", "message": "Unauthorized delivery msg"},
        )
        self.assertEqual(v_intrude.status_code, 403)

        # 6. Admin operational monitor is separate from ordinary chat and authorized via /api/admin/conversations
        self.client.post("/api/auth/login", json={"role": "admin", "username": "admin", "password": "Admin@123"})
        adm_personal = self.client.get("/api/chat/messages").get_json()["messages"]
        self.assertFalse(any(m.get("order_id") == "#ORD7781" for m in adm_personal))
        adm_mon = self.client.get("/api/admin/conversations").get_json()
        self.assertTrue(any(c["order_id"] == "#ORD7781" for c in adm_mon["conversations"]))
        self.assertTrue(any(m.get("order_id") == "#ORD7781" and "chilled separately" in m["message"] for m in adm_mon["messages"]))


if __name__ == "__main__":
    unittest.main()
