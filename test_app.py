import os
import re
import unittest
from unittest.mock import patch
import json
from app import create_app, parse_bulk_card_names
from models import db, User, AllowedEmail, WatchlistItem, VendorPrice, SystemSetting, ActivityLog, MicrocenterItem, MicrocenterHistory
from providers import ScryfallProvider, MightyMeepleProvider, EbayProvider, MicrocenterProvider
from deal_engine import DealEngine
from worker import run_worker_cycle


class ChimeraTestSuite(unittest.TestCase):
    """Test suite for Chimera MTG Market Tracker."""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "DISCORD_WEBHOOK_URL": "",
            "ADMIN_EMAIL": "jpmclaug@gmail.com",
        })
        cls.client = cls.app.test_client()

        with cls.app.app_context():
            db.create_all()

    def login_as(self, email="jpmclaug@gmail.com", is_admin=True):
        """Helper to authenticate test client as a given user."""
        with self.app.app_context():
            allowed = AllowedEmail.get_by_email(email)
            if not allowed:
                allowed = AllowedEmail(
                    email=email,
                    is_admin=is_admin,
                    notes="Test Account",
                    added_by="TestSuite",
                )
                db.session.add(allowed)
                db.session.commit()
            user = User.query.filter(db.func.lower(User.email) == email.lower()).first()
            if not user:
                user = User(
                    email=email,
                    name=email.split("@")[0].capitalize(),
                    is_admin=is_admin,
                    is_active=True,
                )
                db.session.add(user)
                db.session.commit()

            with self.client.session_transaction() as sess:
                sess["user_id"] = user.id
                sess["user_email"] = user.email
                sess["is_admin"] = user.is_admin
            return user

    def setUp(self):
        with self.app.app_context():
            db.session.query(ActivityLog).delete()
            db.session.query(VendorPrice).delete()
            db.session.query(WatchlistItem).delete()
            db.session.query(MicrocenterHistory).delete()
            db.session.query(MicrocenterItem).delete()
            db.session.query(User).delete()
            db.session.query(AllowedEmail).delete()
            db.session.commit()
        self.admin_user = self.login_as("jpmclaug@gmail.com", is_admin=True)

    def test_01_models_and_deal_logic(self):
        """Tests WatchlistItem, VendorPrice, and calculated properties."""
        with self.app.app_context():
            item = WatchlistItem(
                name="Counterspell",
                scryfall_id="test-scryfall-id-001",
                set_code="EMA",
                collector_number="43",
                finish="nonfoil",
                target_price=2.00,
            )
            db.session.add(item)
            db.session.commit()

            # Add vendor prices
            vp1 = VendorPrice(
                watchlist_id=item.id,
                vendor_name="TCGplayer",
                price=2.50,
                condition="NM",
                in_stock=True,
            )
            vp2 = VendorPrice(
                watchlist_id=item.id,
                vendor_name="Mighty Meeple",
                price=1.75,
                condition="LP",
                in_stock=True,
            )
            vp3 = VendorPrice(
                watchlist_id=item.id,
                vendor_name="eBay",
                price=1.50,
                condition="NM",
                in_stock=False,  # Out of stock
            )
            db.session.add_all([vp1, vp2, vp3])
            db.session.commit()

            # Re-fetch item
            fetched = db.session.get(WatchlistItem, item.id)
            self.assertEqual(fetched.name, "Counterspell")
            self.assertEqual(len(fetched.vendor_prices), 3)

            # Lowest in stock should be Mighty Meeple at 1.75 (since eBay at 1.50 is out of stock)
            self.assertEqual(fetched.lowest_in_stock_price, 1.75)
            self.assertTrue(fetched.is_deal)
            self.assertEqual(fetched.savings_amount, 0.25)
            self.assertEqual(fetched.savings_percent, 12.5)
            self.assertEqual(fetched.best_vendor.vendor_name, "Mighty Meeple")

    def test_02_scryfall_provider(self):
        """Tests live Scryfall autocomplete and prints resolution."""
        scryfall = ScryfallProvider()
        suggestions = scryfall.autocomplete("Sol Ring")
        self.assertIsInstance(suggestions, list)
        self.assertIn("Sol Ring", suggestions)

        prints = scryfall.search_card_prints("Sol Ring")
        self.assertGreater(len(prints), 0)
        first_print = prints[0]
        self.assertIn("id", first_print)
        self.assertIn("set_code", first_print)
        self.assertIn("finishes", first_print)

    def test_03_mightymeeple_provider(self):
        """Tests live Mighty Meeple scanner."""
        mm = MightyMeepleProvider()
        res = mm.search_card("Lightning Bolt")
        self.assertEqual(res["vendor_name"], "Mighty Meeple")
        self.assertIn("price", res)
        self.assertIn("in_stock", res)
        self.assertIn("product_url", res)

    def test_04_ebay_provider_url_builder(self):
        """Tests eBay URL construction, proxy filtering, shipping sort parameters, and title validation."""
        ebay = EbayProvider()

        # 1. Standard search URL with proxy exclusions and shipping sort
        url = ebay.build_search_url("Mox Diamond", set_code="STH", finish="foil")
        self.assertIn("Mox+Diamond", url)
        self.assertIn("STH", url)
        self.assertIn("LH_BIN=1", url)
        self.assertIn("_sop=15", url)
        self.assertIn("LH_PrefLoc=1", url)
        self.assertIn("proxy", url)
        self.assertIn("custom", url)

        # 2. Dynamic keyword preservation: 'Pack Leader' should NOT exclude 'pack'
        query_pack = ebay.build_search_query("Pack Leader")
        self.assertIn('"Pack Leader"', query_pack)
        self.assertIn("-(", query_pack)
        # Verify 'pack' is not in the negative exclusion group
        negative_group = query_pack[query_pack.index("-("):]
        self.assertNotIn("pack,", negative_group)
        self.assertNotIn(",pack", negative_group)
        self.assertIn("proxy", negative_group)

        # 3. Double-faced / Split cards use primary face
        query_dfc = ebay.build_search_query("Fable of the Mirror-Breaker // Reflections of Kiki-Jiki", set_code="NEO")
        self.assertIn('"Fable of the Mirror-Breaker"', query_dfc)
        self.assertNotIn("//", query_dfc)

        # 4. Proxy and Junk Title Detector
        self.assertTrue(ebay._is_proxy_or_junk("Ragavan, Nimble Pilferer MTG Proxy Custom Card Foil", "Ragavan, Nimble Pilferer"))
        self.assertTrue(ebay._is_proxy_or_junk("Sol Ring Art Card Modern Horizons", "Sol Ring"))
        self.assertTrue(ebay._is_proxy_or_junk("Black Lotus Playtest Reproduction Fake", "Black Lotus"))
        self.assertTrue(ebay._is_proxy_or_junk("100 MTG Card Lot with chance of Mox Diamond", "Mox Diamond"))
        self.assertTrue(ebay._is_proxy_or_junk("Force of Will MTG Playmat", "Force of Will"))
        self.assertFalse(ebay._is_proxy_or_junk("Ragavan, Nimble Pilferer - Modern Horizons 2 - NM", "Ragavan, Nimble Pilferer"))
        self.assertFalse(ebay._is_proxy_or_junk("Pack Leader - M21 - Mint", "Pack Leader"))

        # 5. Fallback search_card
        res = ebay.search_card("Mox Diamond", reference_price=500.0)
        self.assertEqual(res["vendor_name"], "eBay")
        self.assertGreater(res["price"], 0.0)
        self.assertIn("_sop=15", res["product_url"])
        self.assertIn("LH_PrefLoc=1", res["product_url"])

    def test_05_api_endpoints_and_workflow(self):
        """Tests end-to-end API routes: add card, edit target, refresh, delete."""
        with self.app.app_context():
            # 1. Autocomplete API
            resp = self.client.get("/api/scryfall/autocomplete?q=Brainstorm")
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertIn("Brainstorm", data["suggestions"])

            # 2. Add Card to Watchlist
            add_payload = {
                "scryfall_id": "test-brainstorm-scryfall-id-99",
                "name": "Brainstorm",
                "set_code": "EMA",
                "collector_number": "40",
                "image_uri": "https://cards.scryfall.io/normal/front/1/2/123.jpg",
                "finish": "nonfoil",
                "target_price": 5.00,
            }
            resp = self.client.post(
                "/api/watchlist/add",
                data=json.dumps(add_payload),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 201)
            card_data = resp.get_json()["card"]
            card_id = card_data["id"]
            self.assertEqual(card_data["name"], "Brainstorm")

            # 3. View routes
            resp_index = self.client.get("/")
            self.assertEqual(resp_index.status_code, 200)
            self.assertIn(b"Brainstorm", resp_index.data)

            resp_deals = self.client.get("/deals")
            self.assertEqual(resp_deals.status_code, 200)

            resp_guide = self.client.get("/guide")
            self.assertEqual(resp_guide.status_code, 404)

            # 4. Update Target Price
            resp_edit = self.client.post(
                f"/api/watchlist/update-target/{card_id}",
                data=json.dumps({"target_price": 0.50}),
                content_type="application/json",
            )
            self.assertEqual(resp_edit.status_code, 200)
            self.assertEqual(resp_edit.get_json()["card"]["target_price"], 0.50)

            # 5. Delete Card -> soft-inactivates while preserving record & history
            resp_del = self.client.delete(f"/api/watchlist/delete/{card_id}")
            self.assertEqual(resp_del.status_code, 200)
            inactivated_card = db.session.get(WatchlistItem, card_id)
            self.assertIsNotNone(inactivated_card)
            self.assertFalse(inactivated_card.is_active)
            self.assertEqual(inactivated_card.inactivated_reason, "removed")

    def test_06_any_version_card_flow(self):
        """Tests adding a card with 'Any Version' default tracking and duplicate handling."""
        with self.app.app_context():
            # 1. Add Sol Ring with Any Version (no set_code)
            add_payload = {
                "name": "Sol Ring",
                "is_any_version": True,
                "finish": "nonfoil",
                "target_price": 2.00,
            }
            resp = self.client.post(
                "/api/watchlist/add",
                data=json.dumps(add_payload),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 201)
            data = resp.get_json()["card"]
            self.assertEqual(data["name"], "Sol Ring")
            self.assertTrue(data["is_any_version"])
            self.assertIsNone(data["set_code"])
            item_id = data["id"]

            # 2. Verify duplicate prevention for Any Version
            resp_dup = self.client.post(
                "/api/watchlist/add",
                data=json.dumps(add_payload),
                content_type="application/json",
            )
            self.assertEqual(resp_dup.status_code, 409)

            # 3. Add a specific print of Sol Ring - should succeed alongside Any Version
            specific_payload = {
                "name": "Sol Ring",
                "is_any_version": False,
                "scryfall_id": "test-sol-ring-cc2",
                "set_code": "CC2",
                "collector_number": "1",
                "finish": "nonfoil",
                "target_price": 10.00,
            }
            resp_spec = self.client.post(
                "/api/watchlist/add",
                data=json.dumps(specific_payload),
                content_type="application/json",
            )
            self.assertEqual(resp_spec.status_code, 201)
            spec_data = resp_spec.get_json()["card"]
            self.assertFalse(spec_data["is_any_version"])
            self.assertEqual(spec_data["set_code"], "CC2")

            # 4. View dashboard rendering
            resp_index = self.client.get("/")
            self.assertEqual(resp_index.status_code, 200)
            self.assertIn(b"ANY VERSION", resp_index.data)
            self.assertIn(b"CC2", resp_index.data)

    def test_07_scryfall_cheapest_and_named(self):
        """Tests ScryfallProvider get_card_named and get_cheapest_tcgplayer_price."""
        scryfall = ScryfallProvider()
        named = scryfall.get_card_named("Lightning Bolt")
        self.assertIsNotNone(named)
        self.assertEqual(named["name"], "Lightning Bolt")
        self.assertIn("image_uri", named)

        cheapest = scryfall.get_cheapest_tcgplayer_price("Lightning Bolt", finish="nonfoil")
        self.assertIsNotNone(cheapest)
        self.assertEqual(cheapest["vendor_name"], "TCGplayer")
        self.assertGreater(cheapest["price"], 0.0)

    def test_08_system_settings_and_cadence_api(self):
        """Tests SystemSetting CRUD and /api/settings/cadence endpoints."""
        with self.app.app_context():
            # Test model helpers
            SystemSetting.set_val("test_key", "123.45")
            self.assertEqual(SystemSetting.get_val("test_key"), "123.45")
            self.assertEqual(SystemSetting.get_float("test_key"), 123.45)
            self.assertTrue(SystemSetting.get_bool("non_existent", default=True))

            # Test Telemetry API
            resp_tel = self.client.get("/api/settings/telemetry")
            self.assertEqual(resp_tel.status_code, 200)
            data_tel = resp_tel.get_json()
            self.assertIn("poll_interval_hours", data_tel)
            self.assertIn("auto_poll_enabled", data_tel)

            # Test Cadence Update API
            resp_cad = self.client.post(
                "/api/settings/cadence",
                data=json.dumps({"poll_interval_hours": 2.5, "auto_poll_enabled": True}),
                content_type="application/json",
            )
            self.assertEqual(resp_cad.status_code, 200)
            data_cad = resp_cad.get_json()
            self.assertEqual(data_cad["poll_interval_hours"], 2.5)
            self.assertTrue(data_cad["auto_poll_enabled"])
            self.assertEqual(SystemSetting.get_float("poll_interval_hours"), 2.5)

    def test_09_worker_cycle_execution(self):
        """Tests standalone worker cycle execution."""
        with self.app.app_context():
            deal_engine = DealEngine(app=self.app)
            res = run_worker_cycle(deal_engine, notify=False)
            self.assertTrue(res["success"])
            self.assertIn("count", res)
            self.assertEqual(SystemSetting.get_val("worker_status"), "idle")

    def test_10_mightymeeple_restock_alert_and_toggle(self):
        """Tests Mighty Meeple alert toggle API and restock notification flow."""
        with self.app.app_context():
            item = WatchlistItem(
                user_id=self.admin_user.id,
                name="Force of Will",
                finish="nonfoil",
                target_price=60.00,
                notify_mm_stock=True,
            )
            db.session.add(item)
            db.session.commit()
            item_id = item.id

            # 1. Default should be True
            self.assertTrue(item.notify_mm_stock)

            # 2. Toggle via API -> False
            resp = self.client.post(f"/api/watchlist/toggle-mm-alert/{item_id}")
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertFalse(data["notify_mm_stock"])
            self.assertIn("disabled", data["message"].lower())

            # 3. Toggle back -> True
            resp2 = self.client.post(f"/api/watchlist/toggle-mm-alert/{item_id}")
            self.assertEqual(resp2.status_code, 200)
            data2 = resp2.get_json()
            self.assertTrue(data2["notify_mm_stock"])
            self.assertIn("enabled", data2["message"].lower())

    def test_11_card_scope_update_api(self):
        """Tests updating tracking scope between Any Version (General) and Specific Printings."""
        with self.app.app_context():
            item = WatchlistItem(
                user_id=self.admin_user.id,
                name="Demonic Tutor",
                is_any_version=True,
                finish="nonfoil",
                target_price=35.00,
            )
            db.session.add(item)
            db.session.commit()
            item_id = item.id

            # Update from Any Version to Specific Set (UMA #93)
            scope_payload = {
                "is_any_version": False,
                "scryfall_id": "test-dt-uma-93",
                "set_code": "UMA",
                "collector_number": "93",
                "finish": "foil",
            }
            resp = self.client.post(
                f"/api/watchlist/update-scope/{item_id}",
                data=json.dumps(scope_payload),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 200)
            updated = db.session.get(WatchlistItem, item_id)
            self.assertFalse(updated.is_any_version)
            self.assertEqual(updated.set_code, "UMA")
            self.assertEqual(updated.collector_number, "93")
            self.assertEqual(updated.finish, "foil")

            # Switch back to Any Version
            back_payload = {
                "is_any_version": True,
                "finish": "nonfoil",
            }
            resp_back = self.client.post(
                f"/api/watchlist/update-scope/{item_id}",
                data=json.dumps(back_payload),
                content_type="application/json",
            )
            self.assertEqual(resp_back.status_code, 200)
            updated_back = db.session.get(WatchlistItem, item_id)
            self.assertTrue(updated_back.is_any_version)
            self.assertIsNone(updated_back.set_code)

    def test_12_price_intel_and_benchmarks(self):
        """Tests market price intelligence, suggested deals, and price rating calculation."""
        with self.app.app_context():
            item = WatchlistItem(
                user_id=self.admin_user.id,
                name="Mana Vault",
                finish="nonfoil",
                target_price=50.00,
            )
            db.session.add(item)
            db.session.commit()

            # Add TCGplayer market reference
            vp_tcg = VendorPrice(
                watchlist_id=item.id,
                vendor_name="TCGplayer",
                price=100.00,
                in_stock=True,
            )
            # Add live deal from Mighty Meeple at $75 (25% off)
            vp_mm = VendorPrice(
                watchlist_id=item.id,
                vendor_name="Mighty Meeple",
                price=75.00,
                in_stock=True,
            )
            db.session.add_all([vp_tcg, vp_mm])
            db.session.commit()

            fetched = db.session.get(WatchlistItem, item.id)
            self.assertEqual(fetched.market_price, 100.00)
            self.assertEqual(fetched.suggested_good_price, 90.00)
            self.assertEqual(fetched.suggested_great_price, 80.00)
            # Price ratio = 75 / 100 = 0.75 <= 0.80 -> Great Deal
            self.assertEqual(fetched.price_rating, "Great Deal")
            self.assertTrue(fetched.mm_in_stock)

            # Test API endpoint
            resp = self.client.get("/api/card/price-intel?name=Mana%20Vault")
            self.assertEqual(resp.status_code, 200)
            intel = resp.get_json()
            self.assertEqual(intel["name"], "Mana Vault")
            self.assertIn("market_price", intel)
            self.assertIn("targets", intel)
            self.assertIn("good_deal_10", intel["targets"])
            self.assertIn("great_deal_20", intel["targets"])

    def test_13_ebay_link_modes_and_preferences(self):
        """Tests eBay product_url vs search_url persistence and preference configuration."""
        with self.app.app_context():
            item = WatchlistItem(
                user_id=self.admin_user.id,
                name="Sylvan Library",
                finish="nonfoil",
            )
            db.session.add(item)
            db.session.commit()

            vp_ebay = VendorPrice(
                watchlist_id=item.id,
                vendor_name="eBay",
                price=42.00,
                product_url="https://www.ebay.com/itm/123456789",
                search_url="https://www.ebay.com/sch/i.html?_nkw=Sylvan+Library",
                in_stock=True,
            )
            db.session.add(vp_ebay)
            db.session.commit()

            # Verify VendorPrice serialization contains search_url
            d = vp_ebay.to_dict()
            self.assertEqual(d["product_url"], "https://www.ebay.com/itm/123456789")
            self.assertEqual(d["search_url"], "https://www.ebay.com/sch/i.html?_nkw=Sylvan+Library")

            # Test settings endpoint for eBay link preference
            resp = self.client.post(
                "/api/settings/ebay-preference",
                data=json.dumps({"ebay_link_mode": "search"}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["ebay_link_mode"], "search")
            self.assertEqual(SystemSetting.get_val("ebay_link_mode"), "search")

    def test_14_user_and_allowed_email_models(self):
        """Tests User and AllowedEmail model methods, properties, and serializations."""
        with self.app.app_context():
            allowed = AllowedEmail(
                email="scout@gmail.com",
                notes="Field Scout Recon",
                is_admin=False,
                added_by="Admin",
            )
            db.session.add(allowed)
            db.session.commit()

            self.assertTrue(AllowedEmail.is_allowed("scout@gmail.com"))
            self.assertTrue(AllowedEmail.is_allowed("SCOUT@GMAIL.COM"))  # Case insensitive
            self.assertFalse(AllowedEmail.is_allowed("intruder@gmail.com"))

            entry = AllowedEmail.get_by_email("SCOUT@gmail.com")
            self.assertIsNotNone(entry)
            self.assertEqual(entry.notes, "Field Scout Recon")
            self.assertFalse(entry.is_admin)

            d = entry.to_dict()
            self.assertEqual(d["email"], "scout@gmail.com")
            self.assertEqual(d["notes"], "Field Scout Recon")
            self.assertFalse(d["is_admin"])

            user = User(
                email="scout@gmail.com",
                name="Field Scout",
                is_admin=False,
                is_active=True,
            )
            db.session.add(user)
            db.session.commit()

            u_dict = user.to_dict()
            self.assertEqual(u_dict["email"], "scout@gmail.com")
            self.assertEqual(u_dict["name"], "Field Scout")
            self.assertFalse(u_dict["is_admin"])
            self.assertTrue(u_dict["is_active"])
            self.assertEqual(u_dict["card_count"], 0)

    def test_15_whitelist_access_control_and_auth(self):
        """Tests invite-only whitelist rejection, dev login, and suspension."""
        # Unauthenticated request to / should redirect to /login
        with self.client.session_transaction() as sess:
            sess.clear()

        resp = self.client.get("/", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

        # Attempt dev login with unwhitelisted email -> access denied
        resp = self.client.post(
            "/auth/dev-login",
            data=json.dumps({"email": "unauthorized_user@gmail.com"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 403)

        # Authorize the email in AllowedEmail
        with self.app.app_context():
            allowed = AllowedEmail(email="authorized_cadet@gmail.com", is_admin=False, added_by="Test")
            db.session.add(allowed)
            db.session.commit()

        # Dev login now succeeds
        resp = self.client.post(
            "/auth/dev-login",
            data=json.dumps({"email": "authorized_cadet@gmail.com"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("user", resp.get_json())

        # Suspend user and verify access is rejected
        with self.app.app_context():
            u = User.query.filter_by(email="authorized_cadet@gmail.com").first()
            u.is_active = False
            db.session.commit()

        resp = self.client.post(
            "/auth/dev-login",
            data=json.dumps({"email": "authorized_cadet@gmail.com"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 403)
        self.assertIn("suspended", resp.get_json()["error"].lower())

    def test_16_admin_management_endpoints(self):
        """Tests admin dashboard authorization, adding whitelist, toggling roles, and revoking clearance."""
        # Authenticate as regular non-admin operator
        operator = self.login_as("operator@gmail.com", is_admin=False)

        # Operator attempting to access /admin should be blocked (redirected to / with flash)
        resp = self.client.get("/admin", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/")

        # Operator attempting to call admin API should get 403
        resp = self.client.post(
            "/api/admin/whitelist/add",
            data=json.dumps({"email": "newbie@gmail.com"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 403)

        # Authenticate as Administrator
        admin = self.login_as("jpmclaug@gmail.com", is_admin=True)

        # Admin accessing /admin succeeds
        resp = self.client.get("/admin")
        self.assertEqual(resp.status_code, 200)

        # Admin adding new whitelist email
        resp = self.client.post(
            "/api/admin/whitelist/add",
            data=json.dumps({
                "email": "lead_analyst@gmail.com",
                "notes": "Lead Analyst",
                "is_admin": True,
            }),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)
        res_data = resp.get_json()
        self.assertIn("allowed", res_data)
        new_id = res_data["allowed"]["id"]

        # Admin toggles admin role on the new entry
        resp = self.client.post(f"/api/admin/whitelist/toggle-admin/{new_id}")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.get_json()["is_admin"])

        # Admin revokes clearance
        resp = self.client.post(f"/api/admin/whitelist/delete/{new_id}")
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertFalse(AllowedEmail.is_allowed("lead_analyst@gmail.com"))

        # Admin cannot revoke their own clearance
        with self.app.app_context():
            my_allowed = AllowedEmail.get_by_email("jpmclaug@gmail.com")
            my_id = my_allowed.id
        resp = self.client.post(f"/api/admin/whitelist/delete/{my_id}")
        self.assertEqual(resp.status_code, 400)

    def test_17_multi_user_watchlist_isolation(self):
        """Tests per-user data tenancy: watchlist items and deals are isolated across users."""
        # 1. User Alpha logs in and creates a card
        user_alpha = self.login_as("alpha@gmail.com", is_admin=False)
        with self.app.app_context():
            card_alpha = WatchlistItem(
                user_id=user_alpha.id,
                name="Underground Sea",
                finish="nonfoil",
                target_price=500.0,
            )
            db.session.add(card_alpha)
            db.session.commit()
            card_alpha_id = card_alpha.id

        # User Alpha sees their card
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"Underground Sea", resp.data)

        # 2. User Beta logs in
        user_beta = self.login_as("beta@gmail.com", is_admin=False)

        # User Beta's dashboard should NOT have Underground Sea
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(b"Underground Sea", resp.data)

        # User Beta attempts to edit or delete User Alpha's card -> 404
        resp = self.client.post(f"/api/watchlist/update-target/{card_alpha_id}", data=json.dumps({"target_price": 400.0}), content_type="application/json")
        self.assertEqual(resp.status_code, 404)

        resp = self.client.delete(f"/api/watchlist/delete/{card_alpha_id}")
        self.assertEqual(resp.status_code, 404)

        # User Beta adds their own card
        with self.app.app_context():
            card_beta = WatchlistItem(
                user_id=user_beta.id,
                name="Mox Pearl",
                finish="nonfoil",
                target_price=2000.0,
            )
            db.session.add(card_beta)
            db.session.commit()

        # User Beta sees Mox Pearl, not Underground Sea
        resp = self.client.get("/")
        self.assertIn(b"Mox Pearl", resp.data)
        self.assertNotIn(b"Underground Sea", resp.data)

    def test_18_bulk_card_name_parser(self):
        """Tests parsing of semicolon-separated and multi-line card names."""
        # 1. Exact prompt query (semicolon separated)
        input_str = "Simic Growth Chamber; Tangled Islet; Rimewood Falls; Evolving Wilds; Lush Oasis; Thornwood Falls; Lonely Sandbar; Tranquil Thicket; Bant Panorama"
        parsed = parse_bulk_card_names(input_str)
        self.assertEqual(len(parsed), 9)
        self.assertEqual(parsed[0], "Simic Growth Chamber")
        self.assertEqual(parsed[8], "Bant Panorama")

        # 2. Preserves commas inside card names
        comma_input = "Omnath, Locus of Creation; Ragavan, Nimble Pilferer; Atraxa, Praetors' Voice"
        parsed_comma = parse_bulk_card_names(comma_input)
        self.assertEqual(len(parsed_comma), 3)
        self.assertEqual(parsed_comma[0], "Omnath, Locus of Creation")
        self.assertEqual(parsed_comma[1], "Ragavan, Nimble Pilferer")
        self.assertEqual(parsed_comma[2], "Atraxa, Praetors' Voice")

        # 3. Handles mixed newlines, trailing semicolons, quotes, and deduplication
        messy_input = """
        "Lightning Bolt"; Counterspell;
        Lightning Bolt; 
        "Force of Will"
        
        Sol Ring;
        """
        parsed_messy = parse_bulk_card_names(messy_input)
        self.assertEqual(parsed_messy, ["Lightning Bolt", "Counterspell", "Force of Will", "Sol Ring"])

        # 4. Empty input
        self.assertEqual(parse_bulk_card_names(""), [])
        self.assertEqual(parse_bulk_card_names("   ;  ;; \n\n  "), [])

    def test_19_scryfall_batch_collection(self):
        """Tests live Scryfall /cards/collection batch endpoint."""
        scryfall = ScryfallProvider()
        test_cards = ["Simic Growth Chamber", "Tangled Islet", "Rimewood Falls"]
        found, not_found = scryfall.get_cards_collection(test_cards)
        self.assertEqual(len(found), 3)
        self.assertEqual(len(not_found), 0)
        self.assertIn("simic growth chamber", found)
        self.assertTrue(found["simic growth chamber"]["image_uri"].startswith("http"))
        self.assertIsNotNone(found["simic growth chamber"]["id"])

    def test_20_bulk_add_api_endpoint(self):
        """Tests /api/watchlist/bulk-add with semicolon separated card manifest."""
        with self.app.app_context():
            payload = {
                "cards": "Simic Growth Chamber; Tangled Islet; Rimewood Falls; Evolving Wilds; Lush Oasis; Thornwood Falls; Lonely Sandbar; Tranquil Thicket; Bant Panorama",
                "finish": "nonfoil",
                "target_strategy": "none",
                "notify_mm_stock": True,
            }
            resp = self.client.post("/api/watchlist/bulk-add", data=json.dumps(payload), content_type="application/json")
            self.assertEqual(resp.status_code, 201)
            data = resp.get_json()
            self.assertEqual(data["added_count"], 9)
            self.assertEqual(data["skipped_count"], 0)
            self.assertEqual(data["failed_count"], 0)
            self.assertEqual(len(data["added"]), 9)

            # Verify in DB
            db_cards = WatchlistItem.query.filter_by(user_id=self.admin_user.id).all()
            self.assertEqual(len(db_cards), 9)
            for card in db_cards:
                self.assertTrue(card.is_any_version)
                self.assertEqual(card.finish, "nonfoil")
                self.assertTrue(card.notify_mm_stock)
                self.assertIsNotNone(card.image_uri)

    def test_21_bulk_add_duplicates_and_presets(self):
        """Tests duplicate skipping, target pricing presets, and validation in bulk add."""
        with self.app.app_context():
            # 1. Bulk add first time
            p1 = {
                "cards": "Sol Ring; Mana Vault",
                "finish": "nonfoil",
                "target_strategy": "good_deal_10",
                "notify_mm_stock": True,
            }
            resp1 = self.client.post("/api/watchlist/bulk-add", data=json.dumps(p1), content_type="application/json")
            self.assertEqual(resp1.status_code, 201)
            d1 = resp1.get_json()
            self.assertEqual(d1["added_count"], 2)

            # Target prices should be computed from Scryfall market price (-10%)
            sol_ring = WatchlistItem.query.filter_by(user_id=self.admin_user.id, name="Sol Ring").first()
            self.assertIsNotNone(sol_ring)

            # 2. Re-adding the same cards should skip them
            resp2 = self.client.post("/api/watchlist/bulk-add", data=json.dumps(p1), content_type="application/json")
            self.assertEqual(resp2.status_code, 200)
            d2 = resp2.get_json()
            self.assertEqual(d2["added_count"], 0)
            self.assertEqual(d2["skipped_count"], 2)

            # 3. Empty input should return 400
            resp3 = self.client.post("/api/watchlist/bulk-add", data=json.dumps({"cards": ""}), content_type="application/json")
            self.assertEqual(resp3.status_code, 400)

    def test_22_card_tagging_single_and_bulk(self):
        """Tests card tagging in WatchlistItem model, single add, and bulk add."""
        with self.app.app_context():
            # 1. Single card acquisition with tag
            payload_single = {
                "name": "Doubling Season",
                "is_any_version": True,
                "finish": "nonfoil",
                "target_price": 40.00,
                "tag": "Atraxa Commander",
            }
            resp = self.client.post("/api/watchlist/add", data=json.dumps(payload_single), content_type="application/json")
            self.assertEqual(resp.status_code, 201)
            data = resp.get_json()
            self.assertEqual(data["card"]["tag"], "Atraxa Commander")

            # Check DB item
            card = WatchlistItem.query.filter_by(user_id=self.admin_user.id, name="Doubling Season").first()
            self.assertIsNotNone(card)
            self.assertEqual(card.tag, "Atraxa Commander")
            self.assertEqual(card.to_dict()["tag"], "Atraxa Commander")

            # 2. Bulk acquisition with tag
            payload_bulk = {
                "cards": "Breeding Pool; Watery Grave; Overgrown Tomb",
                "finish": "nonfoil",
                "target_strategy": "none",
                "tag": "Shocklands",
            }
            resp_bulk = self.client.post("/api/watchlist/bulk-add", data=json.dumps(payload_bulk), content_type="application/json")
            self.assertEqual(resp_bulk.status_code, 201)
            b_data = resp_bulk.get_json()
            self.assertEqual(b_data["added_count"], 3)
            for item in b_data["added"]:
                self.assertEqual(item["tag"], "Shocklands")

            # Query all shocklands from DB
            shocklands = WatchlistItem.query.filter_by(user_id=self.admin_user.id, tag="Shocklands").all()
            self.assertEqual(len(shocklands), 3)

    def test_23_tag_update_api_and_filtering(self):
        """Tests tag update endpoints, distinct tags API, and view template tags context."""
        with self.app.app_context():
            # Create a card for testing
            card = WatchlistItem(
                user_id=self.admin_user.id,
                name="Sylvan Library",
                finish="nonfoil",
                target_price=25.00,
                tag="Cube Target",
            )
            db.session.add(card)
            db.session.commit()
            card_id = card.id

            # 1. Update tag via /api/watchlist/update-target/<id>
            resp1 = self.client.post(
                f"/api/watchlist/update-target/{card_id}",
                data=json.dumps({"target_price": 24.00, "tag": "Modern Green"}),
                content_type="application/json",
            )
            self.assertEqual(resp1.status_code, 200)
            self.assertEqual(resp1.get_json()["card"]["tag"], "Modern Green")

            # 2. Quick update tag via /api/watchlist/update-tag/<id>
            resp2 = self.client.post(
                f"/api/watchlist/update-tag/{card_id}",
                data=json.dumps({"tag": "High Priority"}),
                content_type="application/json",
            )
            self.assertEqual(resp2.status_code, 200)
            self.assertEqual(resp2.get_json()["tag"], "High Priority")

            # 3. Clear tag via /api/watchlist/update-tag/<id>
            resp3 = self.client.post(
                f"/api/watchlist/update-tag/{card_id}",
                data=json.dumps({"tag": ""}),
                content_type="application/json",
            )
            self.assertEqual(resp3.status_code, 200)
            self.assertIsNone(resp3.get_json()["tag"])

            # Set tag back to test tag listing API
            card.tag = "Vintage Cube"
            db.session.commit()

            # 4. Fetch distinct tags list
            resp_tags = self.client.get("/api/watchlist/tags")
            self.assertEqual(resp_tags.status_code, 200)
            tags_list = resp_tags.get_json()["tags"]
            self.assertIn("Vintage Cube", tags_list)

            # 5. Verify index view renders tag filter and tag badge
            resp_index = self.client.get("/")
            self.assertEqual(resp_index.status_code, 200)
            self.assertIn(b"Vintage Cube", resp_index.data)
            self.assertIn(b"watchlist-filter-tag", resp_index.data)

    def test_24_mightymeeple_exact_matching_and_accents(self):
        """Tests MightyMeepleProvider title normalization, Art Card exclusion, and exact matching."""
        mm = MightyMeepleProvider()

        # 1. Matching logic unit tests
        self.assertTrue(mm._is_card_name_match("The One Ring [The Lord of the Rings: Tales of Middle-Earth]", "The One Ring"))
        self.assertTrue(mm._is_card_name_match("The One Ring (Borderless) [The Hobbit: Eternal-Legal]", "The One Ring"))
        self.assertFalse(mm._is_card_name_match("One Ring to Rule Them All [The Lord of the Rings: Tales of Middle-Earth]", "The One Ring"))
        self.assertFalse(mm._is_card_name_match("Oath of Eorl [The Lord of the Rings: Tales of Middle-Earth Commander]", "The One Ring"))
        self.assertFalse(mm._is_card_name_match("Sol Ring [Commander Collection: Black]", "The One Ring"))

        # Strict substring / name containment tests (Solitude vs Guardian of Solitude)
        self.assertFalse(mm._is_card_name_match("Guardian of Solitude [Kamigawa: Neon Dynasty]", "Solitude"))
        self.assertFalse(mm._is_card_name_match("Guardian of Solitude [Champions of Kamigawa]", "Solitude"))
        self.assertFalse(mm._is_card_name_match("City of Solitude [Visions]", "Solitude"))
        self.assertTrue(mm._is_card_name_match("Solitude [Modern Horizons 2]", "Solitude"))
        self.assertTrue(mm._is_card_name_match("Solitude (Borderless) [Modern Horizons 2]", "Solitude"))
        self.assertTrue(mm._is_card_name_match("Solitude (Retro) [Modern Horizons 2]", "Solitude"))
        self.assertTrue(mm._is_card_name_match("Guardian of Solitude [Champions of Kamigawa]", "Guardian of Solitude"))
        self.assertFalse(mm._is_card_name_match("Avatar of Fury [Prophecy]", "Fury"))
        self.assertTrue(mm._is_card_name_match("Fury [Modern Horizons 2]", "Fury"))
        self.assertFalse(mm._is_card_name_match("Monument to Endurance (Extended Art) [Aetherdrift]", "Endurance"))
        self.assertTrue(mm._is_card_name_match("Endurance [Lorwyn Eclipsed Commander]", "Endurance"))

        # Accented characters (Dáin -> Dain)
        self.assertTrue(mm._is_card_name_match("Dain of the Ancient Halls (Extended Art) [The Hobbit: Eternal-Legal]", "Dáin of the Ancient Halls"))
        self.assertFalse(mm._is_card_name_match("Wall of Spears [Antiquities]", "Dáin of the Ancient Halls"))
        self.assertFalse(mm._is_card_name_match("Haunting Wind [Antiquities]", "Dáin of the Ancient Halls"))

        # Exclude Art Cards and tokens
        self.assertFalse(mm._is_card_name_match("Dain of the Ancient Halls Art Card [The Hobbit Art Series]", "Dáin of the Ancient Halls"))
        self.assertFalse(mm._is_card_name_match("The One Ring Art Card [The Lord of the Rings Art Series]", "The One Ring"))
        self.assertFalse(mm._is_card_name_match("Elf Token [Lorwyn]", "Timberwatch Elf"))

        # Filter products should return empty if no matches (not products[:3])
        unrelated_products = [
            {"title": "Oath of Eorl [The Lord of the Rings]", "handle": "oath-of-eorl"},
            {"title": "Wall of Spears [Antiquities]", "handle": "wall-of-spears"},
            {"title": "Guardian of Solitude [Champions of Kamigawa]", "handle": "guardian-of-solitude-champions-of-kamigawa"},
        ]
        filtered = mm._filter_products(unrelated_products, "The One Ring", None, None)
        self.assertEqual(len(filtered), 0)

        filtered_solitude = mm._filter_products(unrelated_products, "Solitude", None, None)
        self.assertEqual(len(filtered_solitude), 0)

        # 2. Test _match_variant lowest condition in stock selection
        test_variants = [
            {"title": "Near Mint", "available": True, "price": 2500},
            {"title": "Lightly Played", "available": True, "price": 2200},
            {"title": "Moderately Played", "available": True, "price": 1800},
            {"title": "Heavily Played", "available": True, "price": 1400},
            {"title": "Damaged", "available": True, "price": 1000},
        ]
        # When all are in stock, lowest condition (Damaged, $10.00) should be selected
        match_all = mm._match_variant(test_variants, is_foil_target=False)
        self.assertEqual(match_all["condition"], "Damaged")
        self.assertEqual(match_all["price"], 10.00)
        self.assertTrue(match_all["in_stock"])

        # When Damaged and HP are OOS, MP ($18.00) should be selected
        test_variants_mp = [
            {"title": "Near Mint", "available": True, "price": 2500},
            {"title": "Lightly Played", "available": True, "price": 2200},
            {"title": "Moderately Played", "available": True, "price": 1800},
            {"title": "Heavily Played", "available": False, "price": 1400},
            {"title": "Damaged", "available": False, "price": 1000},
        ]
        match_mp = mm._match_variant(test_variants_mp, is_foil_target=False)
        self.assertEqual(match_mp["condition"], "MP")
        self.assertEqual(match_mp["price"], 18.00)
        self.assertTrue(match_mp["in_stock"])

        # When only NM and LP are in stock, LP ($22.00) should be selected
        test_variants_lp = [
            {"title": "Near Mint", "available": True, "price": 2500},
            {"title": "Lightly Played", "available": True, "price": 2200},
            {"title": "Moderately Played", "available": False, "price": 1800},
        ]
        match_lp = mm._match_variant(test_variants_lp, is_foil_target=False)
        self.assertEqual(match_lp["condition"], "LP")
        self.assertEqual(match_lp["price"], 22.00)
        self.assertTrue(match_lp["in_stock"])

        # When all are out of stock, should return in_stock=False with NM fallback
        test_variants_oos = [
            {"title": "Near Mint", "available": False, "price": 2500},
            {"title": "Lightly Played", "available": False, "price": 2200},
            {"title": "Damaged", "available": False, "price": 1000},
        ]
        match_oos = mm._match_variant(test_variants_oos, is_foil_target=False)
        self.assertEqual(match_oos["condition"], "NM")
        self.assertEqual(match_oos["price"], 25.00)
        self.assertFalse(match_oos["in_stock"])

        # 2. Live searches for The One Ring, Dáin of the Ancient Halls, and Solitude
        res_ring = mm.search_card("The One Ring")
        self.assertEqual(res_ring["vendor_name"], "Mighty Meeple")
        # Ensure it didn't match Oath of Eorl or Sol Ring
        self.assertNotIn("oath-of-eorl", res_ring["product_url"])
        self.assertNotIn("sol-ring", res_ring["product_url"])

        res_dain = mm.search_card("Dáin of the Ancient Halls")
        self.assertEqual(res_dain["vendor_name"], "Mighty Meeple")
        # Ensure it didn't match Wall of Spears or Art Card
        self.assertNotIn("wall-of-spears", res_dain["product_url"])

        res_solitude = mm.search_card("Solitude")
        self.assertEqual(res_solitude["vendor_name"], "Mighty Meeple")
        self.assertNotIn("guardian-of-solitude", res_solitude["product_url"])
    def test_25_mobile_views_and_deals_tag_filtering(self):
        """Tests responsive view modes (Grid, Compact, Swipe Deck) and tag filtering on Registry and Deals pages."""
        with self.app.app_context():
            # Create a deal card with a tag
            item1 = WatchlistItem(
                user_id=self.admin_user.id,
                name="Cyclonic Rift",
                finish="nonfoil",
                target_price=30.00,
                tag="Commander Staples",
            )
            db.session.add(item1)
            db.session.commit()

            vp1 = VendorPrice(
                watchlist_id=item1.id,
                vendor_name="TCGplayer",
                price=25.00,
                condition="NM",
                in_stock=True,
            )
            db.session.add(vp1)
            db.session.commit()

            # 1. Check index page contains all 3 view containers, tag pills, and mobile nav elements
            resp_index = self.client.get("/")
            self.assertEqual(resp_index.status_code, 200)
            self.assertIn(b"watchlist-grid", resp_index.data)
            self.assertIn(b"watchlist-compact", resp_index.data)
            self.assertIn(b"watchlist-swipe", resp_index.data)
            self.assertIn(b"tag-pill", resp_index.data)
            self.assertIn(b"btn-view-grid", resp_index.data)
            self.assertIn(b"btn-view-compact", resp_index.data)
            self.assertIn(b"btn-view-swipe", resp_index.data)
            self.assertIn(b"Commander Staples", resp_index.data)
            self.assertIn(b"btn-logo-menu", resp_index.data)
            self.assertIn(b"logo-dropdown-menu", resp_index.data)
            self.assertIn(b"btn-refresh-all", resp_index.data)
            self.assertIn(b"Acquire", resp_index.data)

            # 2. Check deals page contains all 3 view containers and deals tag filtering
            resp_deals = self.client.get("/deals")
            self.assertEqual(resp_deals.status_code, 200)
            self.assertIn(b"deals-grid", resp_deals.data)
            self.assertIn(b"deals-compact", resp_deals.data)
            self.assertIn(b"deals-swipe", resp_deals.data)
            self.assertIn(b"deals-filter-tag", resp_deals.data)
            self.assertIn(b"deals-search", resp_deals.data)
            self.assertIn(b"deals-tag-pill", resp_deals.data)
            self.assertIn(b"Commander Staples", resp_deals.data)
            self.assertIn(b"Cyclonic Rift", resp_deals.data)

    def test_26_activity_logging_and_usage_frequency(self):
        """Tests tool usage logging, 7-day activity calculation, and last active tracking."""
        with self.app.app_context():
            user = self.login_as("analyst@gmail.com", is_admin=False)

            # 1. Page view logging
            resp_index = self.client.get("/")
            self.assertEqual(resp_index.status_code, 200)

            # 2. Add card logging
            add_payload = {
                "name": "Birds of Paradise",
                "is_any_version": True,
                "finish": "nonfoil",
                "target_price": 5.00,
            }
            resp_add = self.client.post("/api/watchlist/add", data=json.dumps(add_payload), content_type="application/json")
            self.assertEqual(resp_add.status_code, 201)

            # 3. Check logs in DB
            logs = ActivityLog.query.filter_by(user_id=user.id).all()
            self.assertGreaterEqual(len(logs), 2)
            actions = [l.action for l in logs]
            self.assertIn("PAGE_VIEW", actions)
            self.assertIn("CARD_ADD", actions)

            # 4. Check user stats
            u = db.session.get(User, user.id)
            self.assertEqual(u.card_count, 1)
            self.assertGreaterEqual(u.get_usage_past_week(), 2)
            self.assertIsNotNone(u.get_last_active())

            # 5. Check serialization
            u_dict = u.to_dict()
            self.assertEqual(u_dict["card_count"], 1)
            self.assertGreaterEqual(u_dict["usage_past_week"], 2)
            self.assertIsNotNone(u_dict["last_active"])

    def test_27_failed_login_and_security_telemetry(self):
        """Tests logging and admin readout of failed login attempts with IP and failure reason."""
        with self.app.app_context():
            # 1. Attempt login with unwhitelisted email
            resp1 = self.client.post(
                "/auth/dev-login",
                data=json.dumps({"email": "intruder@evil.org"}),
                content_type="application/json",
            )
            self.assertEqual(resp1.status_code, 403)

            # Check failed login log
            log1 = ActivityLog.query.filter_by(action="LOGIN_FAILED", user_email="intruder@evil.org").first()
            self.assertIsNotNone(log1)
            self.assertIn("not on authorized whitelist", log1.details.lower())
            self.assertIsNotNone(log1.ip_address)

            # 2. Attempt login with suspended user
            allowed = AllowedEmail(email="suspended_agent@gmail.com", is_admin=False, added_by="Test")
            db.session.add(allowed)
            db.session.commit()
            susp_user = User(email="suspended_agent@gmail.com", is_admin=False, is_active=False)
            db.session.add(susp_user)
            db.session.commit()

            resp2 = self.client.post(
                "/auth/dev-login",
                data=json.dumps({"email": "suspended_agent@gmail.com"}),
                content_type="application/json",
            )
            self.assertEqual(resp2.status_code, 403)

            # Check suspended log has user_id
            log2 = ActivityLog.query.filter_by(action="LOGIN_FAILED", user_email="suspended_agent@gmail.com").first()
            self.assertIsNotNone(log2)
            self.assertEqual(log2.user_id, susp_user.id)
            self.assertIn("suspended", log2.details.lower())

            # 3. Log in as Admin and verify security panel displays failed attempts
            self.login_as("jpmclaug@gmail.com", is_admin=True)
            resp_admin = self.client.get("/admin")
            self.assertEqual(resp_admin.status_code, 200)
            self.assertIn(b"intruder@evil.org", resp_admin.data)
            self.assertIn(b"suspended_agent@gmail.com", resp_admin.data)
            self.assertIn(b"SECURITY TELEMETRY", resp_admin.data)

    def test_28_admin_all_users_card_surveillance(self):
        """Tests admin visibility into cards added by other users and /api/admin/cards endpoint."""
        with self.app.app_context():
            # Create cards for User 1
            user1 = self.login_as("agent_one@gmail.com", is_admin=False)
            c1 = WatchlistItem(user_id=user1.id, name="Black Lotus", finish="nonfoil", target_price=10000.0, tag="Power 9")
            db.session.add(c1)

            # Create cards for User 2
            user2 = self.login_as("agent_two@gmail.com", is_admin=False)
            c2 = WatchlistItem(user_id=user2.id, name="Mox Sapphire", finish="foil", target_price=5000.0, tag="Vintage")
            db.session.add(c2)
            db.session.commit()

            # Non-admin trying to access /api/admin/cards should be forbidden
            resp_non_admin = self.client.get("/api/admin/cards")
            self.assertEqual(resp_non_admin.status_code, 403)

            # Admin accessing /admin and /api/admin/cards
            self.login_as("jpmclaug@gmail.com", is_admin=True)
            resp_admin = self.client.get("/admin")
            self.assertEqual(resp_admin.status_code, 200)
            self.assertIn(b"Black Lotus", resp_admin.data)
            self.assertIn(b"Mox Sapphire", resp_admin.data)
            self.assertIn(b"agent_one@gmail.com", resp_admin.data)
            self.assertIn(b"agent_two@gmail.com", resp_admin.data)

            # Test /api/admin/cards
            resp_api = self.client.get("/api/admin/cards")
            self.assertEqual(resp_api.status_code, 200)
            data = resp_api.get_json()
            self.assertEqual(data["total"], 2)
            card_names = [c["name"] for c in data["cards"]]
            self.assertIn("Black Lotus", card_names)
            self.assertIn("Mox Sapphire", card_names)

            # Test filter by user_id
            resp_filtered = self.client.get(f"/api/admin/cards?user_id={user1.id}")
            self.assertEqual(resp_filtered.status_code, 200)
            filtered_data = resp_filtered.get_json()
            self.assertEqual(filtered_data["total"], 1)
            self.assertEqual(filtered_data["cards"][0]["name"], "Black Lotus")

    def test_29_mightymeeple_multi_printing_and_set_resolution(self):
        """Tests that Mighty Meeple returns the lowest market price across printings and respects set filters."""
        mm = MightyMeepleProvider()
        scryfall = ScryfallProvider()

        # 1. Any version non-foil should return valid vendor data (in-stock Lorwyn or lowest OOS)
        res_any = mm.search_card("Lys Alana Huntmaster", finish="nonfoil")
        self.assertEqual(res_any["vendor_name"], "Mighty Meeple")
        self.assertGreater(res_any["price"], 0)
        if not res_any.get("in_stock"):
            self.assertLessEqual(res_any["price"], 1.50)

        # 2. Specific set resolution: EMA (Eternal Masters) vs LRW (Lorwyn)
        ema_set_name = scryfall.get_set_name("EMA")
        self.assertEqual(ema_set_name, "Eternal Masters")
        res_ema = mm.search_card("Lys Alana Huntmaster", set_name=ema_set_name, set_code="EMA", finish="nonfoil")
        self.assertIn("eternal-masters", res_ema["product_url"])
        self.assertLessEqual(res_ema["price"], 1.50)

        lrw_set_name = scryfall.get_set_name("LRW")
        self.assertEqual(lrw_set_name, "Lorwyn")
        res_lrw = mm.search_card("Lys Alana Huntmaster", set_name=lrw_set_name, set_code="LRW", finish="nonfoil")
        self.assertIn("lorwyn", res_lrw["product_url"])
        self.assertGreaterEqual(res_lrw["price"], 2.00)

        # 3. Foil search returns foil variant matching finish
        res_foil = mm.search_card("Lys Alana Huntmaster", finish="foil")
        self.assertEqual(res_foil["vendor_name"], "Mighty Meeple")
        self.assertIn("Foil", res_foil["condition"])
        self.assertGreater(res_foil["price"], 0)

    def test_30_buylist_pricing_and_endpoints(self):
        """Tests Mighty Meeple Buylist provider methods and Flask endpoints."""
        mm = MightyMeepleProvider()

        # 1. Test search_buylist for a known staple
        search_res = mm.search_buylist("Sol Ring", limit=5)
        self.assertIn("items", search_res)
        self.assertGreater(search_res["total"], 0)
        first_item = search_res["items"][0]
        self.assertIn("variants", first_item)
        self.assertGreater(len(first_item["variants"]), 0)
        self.assertGreater(first_item["default_lp_credit"], 0)

        # 2. Test bulk_buylist_lookup
        bulk_res = mm.bulk_buylist_lookup(
            card_names=["Sol Ring", "The One Ring"],
            default_condition="Lightly Played",
            default_payout="credit",
        )
        self.assertIn("quotes", bulk_res)
        self.assertIn("summary", bulk_res)
        self.assertEqual(bulk_res["summary"]["total_cards"], 2)
        self.assertGreaterEqual(bulk_res["summary"]["matched_count"], 1)
        self.assertGreater(bulk_res["summary"]["total_credit_value"], 0)

        # 3. Test supported games & sets
        games = mm.get_supported_games()
        self.assertIsInstance(games, list)
        self.assertGreater(len(games), 0)
        game_ids = [g["game_id"] for g in games]
        self.assertIn("mtg", game_ids)

        sets = mm.get_buylist_sets(game="mtg")
        self.assertIsInstance(sets, list)

        # 4. Test Flask Buylist page route
        resp_page = self.client.get("/buylist")
        self.assertEqual(resp_page.status_code, 200)
        self.assertIn(b"Live Buylist", resp_page.data)
        self.assertIn(b"Single Card Search", resp_page.data)
        self.assertIn(b"Bulk Manifest Upload", resp_page.data)

        # 5. Test /api/buylist/search endpoint
        resp_api_search = self.client.get("/api/buylist/search?q=Sol%20Ring")
        self.assertEqual(resp_api_search.status_code, 200)
        data_search = resp_api_search.get_json()
        self.assertIn("items", data_search)
        self.assertGreater(data_search["total"], 0)

        # 6. Test /api/buylist/bulk endpoint
        resp_api_bulk = self.client.post(
            "/api/buylist/bulk",
            json={
                "cards": "Sol Ring; The One Ring; Sheoldred, the Apocalypse",
                "condition": "Lightly Played",
                "payout": "credit",
            },
        )
        self.assertEqual(resp_api_bulk.status_code, 200)
        data_bulk = resp_api_bulk.get_json()
        self.assertIn("quotes", data_bulk)
        self.assertIn("summary", data_bulk)
        self.assertEqual(data_bulk["summary"]["total_cards"], 3)
        self.assertGreaterEqual(data_bulk["summary"]["matched_count"], 2)

        # 7. Test /api/buylist/games and /api/buylist/sets
        resp_games = self.client.get("/api/buylist/games")
        self.assertEqual(resp_games.status_code, 200)
        resp_sets = self.client.get("/api/buylist/sets?game=mtg")
        self.assertEqual(resp_sets.status_code, 200)

    def test_31_specific_variant_matching_mightymeeple(self):
        """Tests precise variant matching on Mighty Meeple across multiple card printings."""
        mm = MightyMeepleProvider()

        # 1. Test Elesh Norn, Mother of Machines - Borderless Manga (ONE #415)
        res_manga = mm.search_card(
            card_name="Elesh Norn, Mother of Machines",
            set_name="Phyrexia: All Will Be One",
            set_code="ONE",
            collector_number="415",
            finish="nonfoil",
        )
        self.assertIn("borderless-manga", res_manga.get("product_url", ""))
        self.assertEqual(res_manga.get("vendor_name"), "Mighty Meeple")

        # 2. Test Elesh Norn, Mother of Machines - Regular (ONE #10)
        res_regular = mm.search_card(
            card_name="Elesh Norn, Mother of Machines",
            set_name="Phyrexia: All Will Be One",
            set_code="ONE",
            collector_number="10",
            finish="nonfoil",
        )
        self.assertNotIn("manga", res_regular.get("product_url", ""))
        self.assertNotIn("oil-slick", res_regular.get("product_url", ""))
        self.assertNotIn("concept", res_regular.get("product_url", ""))
        self.assertIn("elesh-norn-mother-of-machines-phyrexia-all-will-be-one", res_regular.get("product_url", ""))

        # 3. Test Elesh Norn, Mother of Machines - Oil Slick Raised Foil (ONE #345)
        res_oilslick = mm.search_card(
            card_name="Elesh Norn, Mother of Machines",
            set_name="Phyrexia: All Will Be One",
            set_code="ONE",
            collector_number="345",
            finish="foil",
        )
        self.assertIn("oil-slick-raised-foil", res_oilslick.get("product_url", ""))

        # 4. Test Elesh Norn, Mother of Machines - Promo Pack (PONE #10p)
        res_promo_pack = mm.search_card(
            card_name="Elesh Norn, Mother of Machines",
            set_name="Phyrexia: All Will Be One Promos",
            set_code="PONE",
            collector_number="10p",
            finish="nonfoil",
        )
        self.assertIn("promo-pack", res_promo_pack.get("product_url", ""))

        # 5. Test Elesh Norn, Mother of Machines - Prerelease Promo (PONE #10s)
        res_prerelease = mm.search_card(
            card_name="Elesh Norn, Mother of Machines",
            set_name="Phyrexia: All Will Be One Promos",
            set_code="PONE",
            collector_number="10s",
            finish="foil",
        )
        self.assertIn("prerelease", res_prerelease.get("product_url", ""))

        # 6. Test Elesh Norn, Mother of Machines - Any Version (Fallback)
        res_any = mm.search_card(
            card_name="Elesh Norn, Mother of Machines",
            set_name=None,
            set_code=None,
            collector_number=None,
            finish="nonfoil",
        )
        self.assertIsNotNone(res_any.get("product_url"))
        self.assertGreater(res_any.get("price", 0), 0)

        # 7. Test DealEngine.poll_card for a specific variant WatchlistItem
        with self.app.app_context():
            user = User.query.first()
            item_manga = WatchlistItem(
                user_id=user.id if user else None,
                name="Elesh Norn, Mother of Machines",
                scryfall_id="8673ccb2-e960-44a9-917b-c53c91e61a94",
                set_code="ONE",
                collector_number="415",
                finish="nonfoil",
                target_price=80.0,
            )
            db.session.add(item_manga)
            db.session.commit()

            engine = DealEngine(app=self.app)
            poll_res = engine.poll_card(item_manga, notify=False)
            self.assertEqual(poll_res["card_name"], "Elesh Norn, Mother of Machines")
            mm_vp = item_manga.mm_vendor_price
            self.assertIsNotNone(mm_vp)
            self.assertIn("borderless-manga", mm_vp.product_url)

    def test_32_discord_webhook_validation(self):
        """Tests validation of Discord webhook URLs against valid patterns and malicious/invalid inputs."""
        # Valid URLs
        valid_standard = "https://discord.com/api/webhooks/123456789012345678/abcdef_ABCDEF-12345"
        valid_app = "https://discordapp.com/api/webhooks/987654321098765432/token_ABC-123"
        valid_canary = "https://canary.discord.com/api/webhooks/112233445566778899/tokenXYZ"
        valid_ptb = "https://ptb.discord.com/api/webhooks/998877665544332211/token_123"

        for url in (valid_standard, valid_app, valid_canary, valid_ptb):
            is_valid, sanitized = User.validate_discord_webhook_url(url)
            self.assertTrue(is_valid, f"Expected {url} to be valid")
            self.assertEqual(sanitized, url)

        # Valid empty/None (clearing webhook)
        self.assertTrue(User.validate_discord_webhook_url(None)[0])
        self.assertTrue(User.validate_discord_webhook_url("")[0])
        self.assertTrue(User.validate_discord_webhook_url("   ")[0])

        # Invalid URLs
        invalid_urls = [
            "http://discord.com/api/webhooks/12345/abcdef",  # Insecure HTTP
            "https://attacker.com/api/webhooks/12345/abcdef",  # Wrong domain
            "https://discord.com/api/webhooks/nonnumeric/abcdef",  # Non-numeric ID
            "https://discord.com/api/webhooks/12345",  # Missing token
            "https://discord.com/channels/123/456",  # Channel link not webhook
            "javascript:alert(1)",  # XSS probe
            "not a url",
        ]
        for url in invalid_urls:
            is_valid, err = User.validate_discord_webhook_url(url)
            self.assertFalse(is_valid, f"Expected {url} to be rejected")
            self.assertIn("Invalid Discord webhook", err)

    def test_33_discord_webhook_routing_priority(self):
        """Tests the webhook routing priority: Override > Test Environment > User Webhook > System Fallback."""
        with self.app.app_context():
            engine = DealEngine(app=self.app)

            # Create test users
            user_with_wh = User(
                email="user_with_wh@example.com",
                discord_webhook_url="https://discord.com/api/webhooks/1111111111/user_channel_token",
            )
            user_no_wh = User(
                email="user_no_wh@example.com",
                discord_webhook_url=None,
            )
            db.session.add_all([user_with_wh, user_no_wh])
            db.session.commit()

            # 1. Override URL takes highest priority
            override = "https://discord.com/api/webhooks/9999999999/override_token"
            resolved = engine.get_effective_webhook_url(user=user_with_wh, override_url=override)
            self.assertEqual(resolved, override)

            # 2. Test Environment routing (when app is in non-testing mode vs testing mode)
            self.app.config["TESTING"] = True
            self.app.config["DISCORD_TEST_WEBHOOK_URL"] = "https://discord.com/api/webhooks/8888888888/test_channel_token"
            test_resolved = engine.get_effective_webhook_url(user=user_with_wh, is_test_event=True)
            self.assertEqual(test_resolved, "https://discord.com/api/webhooks/8888888888/test_channel_token")

            # Reset TESTING to test production routing
            self.app.config["TESTING"] = False
            self.app.config["DISCORD_WEBHOOK_URL"] = "https://discord.com/api/webhooks/0000000000/global_default_token"

            # 3. User with custom webhook routes to their personal channel
            user_resolved = engine.get_effective_webhook_url(user=user_with_wh)
            self.assertEqual(user_resolved, user_with_wh.discord_webhook_url)

            # 4. User without custom webhook falls back to global default
            fallback_resolved = engine.get_effective_webhook_url(user=user_no_wh)
            self.assertEqual(fallback_resolved, "https://discord.com/api/webhooks/0000000000/global_default_token")

            # Restore TESTING
            self.app.config["TESTING"] = True

    def test_34_user_webhook_api_endpoints(self):
        """Tests the user settings and webhook update REST API endpoints."""
        # 1. GET /api/user/settings
        resp = self.client.get("/api/user/settings")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("user", data)
        self.assertIn("discord_webhook_url", data)

        # 2. POST /api/user/settings/webhook with valid URL
        valid_wh = "https://discord.com/api/webhooks/222333444555/valid_token_xyz"
        resp_post = self.client.post(
            "/api/user/settings/webhook",
            json={"discord_webhook_url": valid_wh},
        )
        self.assertEqual(resp_post.status_code, 200)
        post_data = resp_post.get_json()
        self.assertEqual(post_data["discord_webhook_url"], valid_wh)

        # Verify persisted in database
        with self.app.app_context():
            current_admin = User.query.filter_by(email="jpmclaug@gmail.com").first()
            self.assertEqual(current_admin.discord_webhook_url, valid_wh)

        # 3. POST /api/user/settings/webhook with invalid URL
        resp_invalid = self.client.post(
            "/api/user/settings/webhook",
            json={"discord_webhook_url": "https://malicious-site.com/fake-hook"},
        )
        self.assertEqual(resp_invalid.status_code, 400)
        self.assertIn("error", resp_invalid.get_json())

        # 4. POST /api/user/settings/webhook to clear webhook
        resp_clear = self.client.post(
            "/api/user/settings/webhook",
            json={"discord_webhook_url": ""},
        )
        self.assertEqual(resp_clear.status_code, 200)
        self.assertIsNone(resp_clear.get_json()["discord_webhook_url"])

    def test_35_discord_test_notification_dispatch_and_error_handling(self):
        """Tests test notification dispatch and graceful error handling for 429 and connection failures."""
        from unittest.mock import patch, MagicMock

        # Mock successful request
        mock_success = MagicMock()
        mock_success.status_code = 204

        with patch("requests.post", return_value=mock_success) as mock_post:
            test_wh = "https://discord.com/api/webhooks/333444555666/test_token"
            resp = self.client.post("/api/discord/test", json={"webhook_url": test_wh})
            self.assertEqual(resp.status_code, 200)
            mock_post.assert_called_once()
            called_url = mock_post.call_args[0][0]
            self.assertEqual(called_url, test_wh)

        # Mock 429 rate limit error
        mock_429 = MagicMock()
        mock_429.status_code = 429
        mock_429.text = "You are being rate limited."
        with patch("requests.post", return_value=mock_429):
            resp_429 = self.client.post("/api/discord/test", json={"webhook_url": test_wh})
            self.assertEqual(resp_429.status_code, 400)
            self.assertIn("Rate Limit", resp_429.get_json().get("error", ""))

        # Mock connection error
        with patch("requests.post", side_effect=Exception("Connection timed out")):
            resp_err = self.client.post("/api/discord/test", json={"webhook_url": test_wh})
            self.assertEqual(resp_err.status_code, 400)
            self.assertIn("Connection failed", resp_err.get_json().get("error", ""))

    def test_36_microcenter_models_and_day_over_day_logic(self):
        """Tests MicrocenterItem and MicrocenterHistory model creation, calculations, and day-over-day logic."""
        from datetime import datetime, timezone, timedelta

        with self.app.app_context():
            now = datetime.now(timezone.utc)
            item = MicrocenterItem(
                sku="068353",
                product_id="713674",
                name="Magic: The Gathering - The Hobbit (Scene Box)",
                product_url="https://www.microcenter.com/product/713674/hobbit-scene-box",
                image_url="https://productimages.microcenter.com/0713674_068353.jpg",
                current_price=41.99,
                previous_price=49.99,
                original_price=54.99,
                in_stock=True,
                stock_count=25,
                stock_text="25+ IN STOCK at Charlotte Store",
                store_id="175",
                store_name="Charlotte",
                target_price=45.00,
                first_seen_at=now - timedelta(days=3),
                last_scanned_at=now,
                last_price_change_at=now - timedelta(days=1),
                is_active=True,
            )
            db.session.add(item)
            db.session.commit()

            # Verify calculated properties
            self.assertEqual(item.price_change_amount, -8.00)
            self.assertEqual(item.price_change_percent, -16.0)
            self.assertTrue(item.has_price_dropped)
            self.assertEqual(item.savings_from_original, 13.00)
            self.assertTrue(item.is_deal)

            # Add historical snapshot from 2 days ago
            hist_entry = MicrocenterHistory(
                item_id=item.id,
                price=49.99,
                original_price=54.99,
                in_stock=True,
                stock_count=20,
                stock_text="20 IN STOCK",
                price_change=0.0,
                stock_change=0,
                recorded_at=now - timedelta(days=2),
            )
            db.session.add(hist_entry)
            db.session.commit()

            # Test day-over-day calculation
            dod = item.get_day_over_day_change()
            self.assertTrue(dod["has_baseline"])
            self.assertEqual(dod["price_delta"], -8.00)
            self.assertEqual(dod["baseline_price"], 49.99)
            self.assertEqual(dod["stock_delta"], 5)  # 25 - 20

            # Test clean name extraction
            self.assertEqual(item.display_name, "The Hobbit (Scene Box)")
            self.assertEqual(
                MicrocenterItem.clean_name_text("Wizards of the Coast Magic: The Gathering - Marvel Super Heroes (Bundle)"),
                "Marvel Super Heroes (Bundle)"
            )

            # Test serialization
            data = item.to_dict(include_history=True)
            self.assertEqual(data["sku"], "068353")
            self.assertEqual(data["current_price"], 41.99)
            self.assertEqual(data["display_name"], "The Hobbit (Scene Box)")
            self.assertTrue(data["notify_on_low_stock"])
            self.assertEqual(data["store_id"], "175")
            self.assertEqual(len(data["history"]), 1)

    def test_37_microcenter_html_parser(self):
        """Tests MicrocenterProvider parsing of search results HTML."""
        provider = MicrocenterProvider(store_id="175", store_name="Charlotte")

        sample_html = """
        <ul class="list">
            <li class="product_wrapper" id="pwrapper_0">
                <div class="result_left">
                    <a class="favorite" data-id="713674" data-name="Magic: The Gathering - The Hobbit (Scene Box)" href="#"></a>
                    <a class="image2" data-id="713674" data-name="Magic: The Gathering - The Hobbit (Scene Box)" data-price="41.99" href="/product/713674/hobbit">
                        <img class="SearchResultProductImage" src="https://productimages.microcenter.com/0713674_068353.jpg" />
                    </a>
                </div>
                <div class="result_right">
                    <div class="details">
                        <p class="sku">SKU: 068353</p>
                        <div class="pDescription">
                            <a href="/product/713674/hobbit">Wizards of the Coast Magic: The Gathering - The Hobbit (Scene Box)</a>
                        </div>
                        <div class="price_wrapper">
                            <div class="stock">
                                <span class="inventoryCnt">25+ <span class="msgInStock">IN STOCK</span></span>
                                <span class="storeName">at Charlotte Store</span>
                            </div>
                            <div class="price">
                                <span itemprop="price"><span class="upper">$</span>41.99</span>
                            </div>
                            <div class="rebate-price">
                                <span class="price strike">$54.99</span>
                            </div>
                        </div>
                    </div>
                </div>
            </li>
            <li class="product_wrapper" id="pwrapper_1">
                <div class="result_left">
                    <a class="image2" data-id="712055" data-name="MTG Marvel Play Booster" data-price="5.99" href="/product/712055/marvel">
                        <img class="SearchResultProductImage" src="https://productimages.microcenter.com/0712055_050625.jpg" />
                    </a>
                </div>
                <div class="result_right">
                    <div class="details">
                        <p class="sku">SKU: 050625</p>
                        <div class="pDescription">
                            <a href="/product/712055/marvel">Magic: The Gathering - Marvel Super Heroes (Play Booster Sleeve)</a>
                        </div>
                        <div class="price_wrapper">
                            <div class="stock">
                                <span class="inventoryCnt">4 IN STOCK</span>
                            </div>
                            <div class="price">
                                <span itemprop="price">$5.99</span>
                            </div>
                        </div>
                    </div>
                </div>
            </li>
            <li class="product_wrapper" id="pwrapper_2">
                <div class="result_left">
                    <a class="image2" data-id="708000" data-name="MTG TMNT Pizza Bundle" data-price="89.99" href="/product/708000/tmnt">
                        <img class="SearchResultProductImage" src="https://productimages.microcenter.com/0708000_999458.jpg" />
                    </a>
                </div>
                <div class="result_right">
                    <div class="details">
                        <p class="sku">SKU: 999458</p>
                        <div class="pDescription">
                            <a href="/product/708000/tmnt">Magic: The Gathering - TMNT (Pizza Bundle)</a>
                        </div>
                        <div class="price_wrapper">
                            <div class="stock">
                                Sold Out at Charlotte Store
                            </div>
                            <div class="price">
                                <span itemprop="price">$89.99</span>
                            </div>
                        </div>
                    </div>
                </div>
            </li>
        </ul>
        """

        products = provider.parse_search_html(sample_html)
        self.assertEqual(len(products), 3)

        # Item 1: In stock 25+, discounted
        p1 = products[0]
        self.assertEqual(p1["sku"], "068353")
        self.assertEqual(p1["product_id"], "713674")
        self.assertEqual(p1["price"], 41.99)
        self.assertEqual(p1["original_price"], 54.99)
        self.assertTrue(p1["in_stock"])
        self.assertEqual(p1["stock_count"], 25)
        self.assertEqual(p1["product_url"], "https://www.microcenter.com/product/713674/hobbit")
        self.assertEqual(p1["image_url"], "https://productimages.microcenter.com/0713674_068353.jpg")

        # Item 2: Low stock (4)
        p2 = products[1]
        self.assertEqual(p2["sku"], "050625")
        self.assertEqual(p2["price"], 5.99)
        self.assertTrue(p2["in_stock"])
        self.assertEqual(p2["stock_count"], 4)

        # Item 3: Sold out
        p3 = products[2]
        self.assertEqual(p3["sku"], "999458")
        self.assertEqual(p3["price"], 89.99)
        self.assertFalse(p3["in_stock"])
        self.assertEqual(p3["stock_count"], 0)

    def test_38_microcenter_sync_and_change_detection(self):
        """Tests MicrocenterProvider sync_inventory detecting new items, price drops, and restocks."""
        from unittest.mock import patch

        provider = MicrocenterProvider(store_id="175", store_name="Charlotte")
        mock_products_initial = [
            {
                "sku": "111222",
                "product_id": "800001",
                "name": "MTG Modern Horizons 3 Bundle",
                "price": 69.99,
                "original_price": 79.99,
                "in_stock": False,
                "stock_count": 0,
                "stock_text": "Sold Out",
                "product_url": "https://www.microcenter.com/product/800001/mh3-bundle",
                "image_url": "https://productimages.microcenter.com/0800001_111222.jpg",
                "store_id": "175",
                "store_name": "Charlotte",
            }
        ]

        with self.app.app_context():
            # Initial Sync: New item inserted
            with patch.object(provider, "scrape_charlotte_inventory", return_value=mock_products_initial):
                res1 = provider.sync_inventory(notify=False)
                self.assertTrue(res1["success"])
                self.assertEqual(res1["new_items"], 1)

            item = MicrocenterItem.query.filter_by(sku="111222").first()
            self.assertIsNotNone(item)
            self.assertEqual(item.current_price, 69.99)
            self.assertFalse(item.in_stock)

            # Second Sync: Price drop + Restock
            mock_products_updated = [
                {
                    "sku": "111222",
                    "product_id": "800001",
                    "name": "MTG Modern Horizons 3 Bundle",
                    "price": 59.99,  # $10 drop
                    "original_price": 79.99,
                    "in_stock": True,  # Restocked
                    "stock_count": 10,
                    "stock_text": "10 IN STOCK",
                    "product_url": "https://www.microcenter.com/product/800001/mh3-bundle",
                    "image_url": "https://productimages.microcenter.com/0800001_111222.jpg",
                    "store_id": "175",
                    "store_name": "Charlotte",
                }
            ]

            with patch.object(provider, "scrape_charlotte_inventory", return_value=mock_products_updated):
                res2 = provider.sync_inventory(notify=False)
                self.assertTrue(res2["success"])
                self.assertEqual(res2["price_changes"], 1)
                self.assertEqual(res2["restocks"], 1)

            updated_item = MicrocenterItem.query.filter_by(sku="111222").first()
            self.assertEqual(updated_item.current_price, 59.99)
            self.assertEqual(updated_item.previous_price, 69.99)
            self.assertTrue(updated_item.in_stock)
            self.assertEqual(updated_item.stock_count, 10)

            # Verify history records created
            history_rows = MicrocenterHistory.query.filter_by(item_id=updated_item.id).all()
            self.assertGreaterEqual(len(history_rows), 2)

    def test_39_microcenter_discord_alert_embeds(self):
        """Tests DealEngine dispatching Discord embeds for MicroCenter price drops and restocks."""
        from unittest.mock import patch, MagicMock

        deal_engine = DealEngine(app=self.app)

        with self.app.app_context():
            item = MicrocenterItem(
                sku="333444",
                name="MTG Commander Masters Set Booster Box",
                product_url="https://www.microcenter.com/product/900001/cmm-box",
                image_url="https://productimages.microcenter.com/0900001_333444.jpg",
                current_price=249.99,
                previous_price=299.99,
                in_stock=True,
                stock_count=6,
                stock_text="6 IN STOCK at Charlotte Store",
                store_id="175",
                store_name="Charlotte",
            )
            db.session.add(item)
            db.session.commit()

            # Mock successful Discord post
            mock_resp = MagicMock()
            mock_resp.status_code = 204

            test_wh = "https://discord.com/api/webhooks/777888999/microcenter_token"

            with patch("requests.post", return_value=mock_resp) as mock_post:
                # 1. Price Alert
                sent_price = deal_engine.send_discord_microcenter_price_alert(
                    item=item,
                    old_price=299.99,
                    new_price=249.99,
                    webhook_url=test_wh,
                )
                self.assertTrue(sent_price)
                mock_post.assert_called_once()
                call_args = mock_post.call_args[1]["json"]
                self.assertIn("MicroCenter Price Alert", call_args["embeds"][0]["title"])
                self.assertIn("Price Drop", call_args["embeds"][0]["description"])

            with patch("requests.post", return_value=mock_resp) as mock_post:
                # 2. Restock Alert
                sent_restock = deal_engine.send_discord_microcenter_restock_alert(
                    item=item,
                    webhook_url=test_wh,
                )
                self.assertTrue(sent_restock)
                mock_post.assert_called_once()
                call_args = mock_post.call_args[1]["json"]
                self.assertIn("MicroCenter Restock", call_args["embeds"][0]["title"])

            with patch("requests.post", return_value=mock_resp) as mock_post:
                # 3. Low Stock Alert
                sent_low_stock = deal_engine.send_discord_microcenter_low_stock_alert(
                    item=item,
                    webhook_url=test_wh,
                )
                self.assertTrue(sent_low_stock)
                mock_post.assert_called_once()
                call_args = mock_post.call_args[1]["json"]
                self.assertIn("MicroCenter Low Stock Alert", call_args["embeds"][0]["title"])

    def test_40_microcenter_web_routes_and_api(self):
        """Tests all MicroCenter HTTP endpoints (/microcenter and /api/microcenter/*)."""
        from unittest.mock import patch

        with self.app.app_context():
            item1 = MicrocenterItem(
                sku="068353",
                product_id="713674",
                name="The Hobbit (Scene Box)",
                product_url="https://www.microcenter.com/product/713674/hobbit",
                image_url="https://productimages.microcenter.com/0713674_068353.jpg",
                current_price=41.99,
                previous_price=49.99,
                original_price=54.99,
                in_stock=True,
                stock_count=25,
                stock_text="25+ IN STOCK at Charlotte Store",
                store_id="175",
                store_name="Charlotte",
                target_price=45.00,
            )
            item2 = MicrocenterItem(
                sku="999458",
                product_id="708000",
                name="TMNT (Pizza Bundle)",
                product_url="https://www.microcenter.com/product/708000/tmnt",
                image_url="https://productimages.microcenter.com/0708000_999458.jpg",
                current_price=89.99,
                in_stock=False,
                stock_count=0,
                stock_text="Sold Out",
                store_id="175",
                store_name="Charlotte",
            )
            db.session.add_all([item1, item2])
            db.session.commit()

            # Add a history entry for item1 with non-zero change
            hist = MicrocenterHistory(
                item_id=item1.id,
                price=41.99,
                original_price=54.99,
                in_stock=True,
                stock_count=25,
                price_change=-8.00,
                stock_change=5,
            )
            db.session.add(hist)
            db.session.commit()

        # 1. GET /microcenter
        resp_page = self.client.get("/microcenter")
        self.assertEqual(resp_page.status_code, 200)
        self.assertIn(b"MicroCenter Magic: The Gathering Intelligence", resp_page.data)
        self.assertIn(b"Store #175", resp_page.data)

        # 2. GET /api/microcenter/items
        resp_items = self.client.get("/api/microcenter/items")
        self.assertEqual(resp_items.status_code, 200)
        items_data = resp_items.get_json()
        self.assertEqual(items_data["count"], 2)
        self.assertEqual(items_data["in_stock_tracked"], 1)

        # Search filter
        resp_search = self.client.get("/api/microcenter/items?q=Hobbit")
        self.assertEqual(resp_search.status_code, 200)
        self.assertEqual(resp_search.get_json()["count"], 1)

        # In-Stock filter
        resp_stock = self.client.get("/api/microcenter/items?filter=in_stock")
        self.assertEqual(resp_stock.status_code, 200)
        self.assertEqual(resp_stock.get_json()["count"], 1)

        # 3. GET /api/microcenter/history/<id>
        with self.app.app_context():
            i1 = MicrocenterItem.query.filter_by(sku="068353").first()
            item1_id = i1.id

        resp_hist = self.client.get(f"/api/microcenter/history/{item1_id}")
        self.assertEqual(resp_hist.status_code, 200)
        hist_data = resp_hist.get_json()
        self.assertEqual(hist_data["item"]["sku"], "068353")
        self.assertEqual(len(hist_data["history"]), 1)

        # 4. POST /api/microcenter/item/<id>/update
        resp_update = self.client.post(
            f"/api/microcenter/item/{item1_id}/update",
            json={
                "target_price": 39.99,
                "notify_on_price_change": True,
                "notify_on_restock": False,
                "notify_on_low_stock": True,
            },
        )
        self.assertEqual(resp_update.status_code, 200)
        updated_json = resp_update.get_json()
        self.assertTrue(updated_json["success"])
        self.assertEqual(updated_json["item"]["target_price"], 39.99)
        self.assertFalse(updated_json["item"]["notify_on_restock"])
        self.assertTrue(updated_json["item"]["notify_on_low_stock"])

        # 5. GET /api/microcenter/changes
        resp_changes = self.client.get("/api/microcenter/changes")
        self.assertEqual(resp_changes.status_code, 200)
        changes_data = resp_changes.get_json()
        self.assertGreaterEqual(changes_data["count"], 1)
        self.assertEqual(changes_data["events"][0]["sku"], "068353")

        # 6. POST /api/microcenter/sync
        mock_sync_result = {
            "success": True,
            "message": "Synchronized 23 items",
            "total_scanned": 23,
            "new_items": 0,
            "updated_items": 23,
            "price_changes": 0,
            "restocks": 0,
        }
        with patch.object(DealEngine, "sync_microcenter", return_value=mock_sync_result):
            resp_sync = self.client.post("/api/microcenter/sync")
            self.assertEqual(resp_sync.status_code, 200)
            self.assertTrue(resp_sync.get_json()["success"])

    def test_system_overview_routes(self):
        """Tests accessibility and content rendering of the Tactical Field Manual & System Overview."""
        # 1. Unauthenticated request to /system-overview
        resp = self.client.get("/system-overview")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")
        self.assertIn("Tactical Field Manual & System Overview", html)
        self.assertIn("Nonland Average Mana Value (AMV)", html)
        self.assertIn("Mana Pip Demand vs. Mana Source Supply", html)
        self.assertIn("Registry Dashboard", html)
        self.assertIn("Priority Deals", html)
        self.assertIn("Buylist Scanner", html)
        self.assertIn("MicroCenter Charlotte", html)
        self.assertIn("Commander Intel", html)
        self.assertIn("Fleet Overview", html)
        self.assertIn("Admin Console", html)

        # 2. Test route alias /field-manual
        resp_alias = self.client.get("/field-manual")
        self.assertEqual(resp_alias.status_code, 200)

        # 3. Authenticated request logs activity
        self.login_as("guide_reader@gmail.com", is_admin=False)
        resp_auth = self.client.get("/system-overview")
        self.assertEqual(resp_auth.status_code, 200)
        self.assertIn("Tactical Field Manual & System Overview", resp_auth.data.decode("utf-8"))

    def test_bulk_delete_watchlist_items(self):
        """Tests bulk deletion of watchlist targets, cascading vendor price cleanup, and user isolation."""
        with self.app.app_context():
            user1 = self.admin_user
            user2 = self.login_as("operator_beta@gmail.com", is_admin=False)

            # Re-login as user 1
            self.login_as("jpmclaug@gmail.com", is_admin=True)

            # Create cards for user 1
            c1 = WatchlistItem(name="Sol Ring", user_id=user1.id, finish="nonfoil")
            c2 = WatchlistItem(name="Mana Crypt", user_id=user1.id, finish="nonfoil")
            c3 = WatchlistItem(name="Rhystic Study", user_id=user1.id, finish="nonfoil")
            # Create card for user 2
            c_other = WatchlistItem(name="Black Lotus", user_id=user2.id, finish="nonfoil")
            db.session.add_all([c1, c2, c3, c_other])
            db.session.commit()

            # Add vendor price to c1 and c2
            vp1 = VendorPrice(watchlist_id=c1.id, vendor_name="TCGplayer", price=1.50, in_stock=True)
            vp2 = VendorPrice(watchlist_id=c2.id, vendor_name="Mighty Meeple", price=150.00, in_stock=True)
            db.session.add_all([vp1, vp2])
            db.session.commit()
            vp1_id, vp2_id = vp1.id, vp2.id
            c1_id, c2_id, c3_id, c_other_id = c1.id, c2.id, c3.id, c_other.id

            # 1. Invalid payload tests
            resp_bad1 = self.client.post("/api/watchlist/bulk-delete", data=json.dumps({}), content_type="application/json")
            self.assertEqual(resp_bad1.status_code, 400)

            resp_bad2 = self.client.post("/api/watchlist/bulk-delete", data=json.dumps({"card_ids": "not-a-list"}), content_type="application/json")
            self.assertEqual(resp_bad2.status_code, 400)

            resp_bad3 = self.client.post("/api/watchlist/bulk-delete", data=json.dumps({"card_ids": ["invalid-id"]}), content_type="application/json")
            self.assertEqual(resp_bad3.status_code, 400)

            # 2. Attempting to delete another user's card
            resp_iso = self.client.post("/api/watchlist/bulk-delete", data=json.dumps({"card_ids": [c_other_id]}), content_type="application/json")
            self.assertEqual(resp_iso.status_code, 404)
            self.assertIsNotNone(db.session.get(WatchlistItem, c_other_id))

            # 3. Bulk delete user 1's cards (c1 and c2) plus user 2's card (c_other should be ignored/excluded)
            resp_del = self.client.post(
                "/api/watchlist/bulk-delete",
                data=json.dumps({"card_ids": [c1_id, c2_id, c_other_id]}),
                content_type="application/json",
            )
            self.assertEqual(resp_del.status_code, 200)
            data = resp_del.get_json()
            self.assertEqual(data["count"], 2)
            self.assertIn(c1_id, data["deleted_ids"])
            self.assertIn(c2_id, data["deleted_ids"])
            self.assertNotIn(c_other_id, data["deleted_ids"])

            # Verify database state (soft-inactivated with VendorPrice history preserved)
            c1_db = db.session.get(WatchlistItem, c1_id)
            c2_db = db.session.get(WatchlistItem, c2_id)
            self.assertIsNotNone(c1_db)
            self.assertIsNotNone(c2_db)
            self.assertFalse(c1_db.is_active)
            self.assertFalse(c2_db.is_active)
            self.assertEqual(c1_db.inactivated_reason, "removed")
            self.assertEqual(c2_db.inactivated_reason, "removed")
            self.assertIsNotNone(db.session.get(VendorPrice, vp1_id))
            self.assertIsNotNone(db.session.get(VendorPrice, vp2_id))
            self.assertTrue(db.session.get(WatchlistItem, c3_id).is_active)
            self.assertTrue(db.session.get(WatchlistItem, c_other_id).is_active)

            # Verify activity telemetry log
            log = ActivityLog.query.filter_by(action="CARD_BULK_DELETE", user_id=user1.id).first()
            self.assertIsNotNone(log)
            self.assertIn("Bulk removed 2 targets", log.details)

    def test_bulk_tag_watchlist_items(self):
        """Tests bulk tag assignment, tag clearing, and user isolation."""
        with self.app.app_context():
            user1 = self.admin_user
            user2 = self.login_as("operator_gamma@gmail.com", is_admin=False)

            self.login_as("jpmclaug@gmail.com", is_admin=True)

            c1 = WatchlistItem(name="Lightning Bolt", user_id=user1.id, finish="nonfoil", tag=None)
            c2 = WatchlistItem(name="Lava Spike", user_id=user1.id, finish="nonfoil", tag="Legacy")
            c_other = WatchlistItem(name="Counterspell", user_id=user2.id, finish="nonfoil", tag="Control")
            db.session.add_all([c1, c2, c_other])
            db.session.commit()
            c1_id, c2_id, c_other_id = c1.id, c2.id, c_other.id

            # 1. Invalid payload
            resp_bad = self.client.post("/api/watchlist/bulk-tag", data=json.dumps({"card_ids": []}), content_type="application/json")
            self.assertEqual(resp_bad.status_code, 400)

            # 2. Isolation check
            resp_iso = self.client.post("/api/watchlist/bulk-tag", data=json.dumps({"card_ids": [c_other_id], "tag": "Burn"}), content_type="application/json")
            self.assertEqual(resp_iso.status_code, 404)
            self.assertEqual(db.session.get(WatchlistItem, c_other_id).tag, "Control")

            # 3. Bulk apply tag
            resp_tag = self.client.post(
                "/api/watchlist/bulk-tag",
                data=json.dumps({"card_ids": [c1_id, c2_id], "tag": "Modern Burn"}),
                content_type="application/json",
            )
            self.assertEqual(resp_tag.status_code, 200)
            data = resp_tag.get_json()
            self.assertEqual(data["count"], 2)
            self.assertEqual(data["tag"], "Modern Burn")

            c1_db = db.session.get(WatchlistItem, c1_id)
            c2_db = db.session.get(WatchlistItem, c2_id)
            self.assertEqual(c1_db.tag, "Modern Burn")
            self.assertEqual(c2_db.tag, "Modern Burn")

            # 4. Bulk clear tag
            resp_clear = self.client.post(
                "/api/watchlist/bulk-tag",
                data=json.dumps({"card_ids": [c1_id, c2_id], "tag": ""}),
                content_type="application/json",
            )
            self.assertEqual(resp_clear.status_code, 200)
            self.assertIsNone(resp_clear.get_json()["tag"])

            db.session.refresh(c1_db)
            db.session.refresh(c2_db)
            self.assertIsNone(c1_db.tag)
            self.assertIsNone(c2_db.tag)

            # Verify activity telemetry log
            log = ActivityLog.query.filter_by(action="CARD_BULK_TAG", user_id=user1.id).first()
            self.assertIsNotNone(log)

    def test_ui_bulk_controls_rendered(self):
        """Tests that registry dashboard contains multi-card selection and bulk operation elements."""
        with self.app.app_context():
            user = self.admin_user
            card = WatchlistItem(name="Demonic Tutor", user_id=user.id, finish="nonfoil")
            db.session.add(card)
            db.session.commit()

            resp = self.client.get("/")
            self.assertEqual(resp.status_code, 200)
            html = resp.data.decode("utf-8")
            self.assertIn("btn-toggle-select-mode", html)
            self.assertIn("watchlist-bulk-bar", html)
            self.assertIn("card-select-checkbox", html)
            self.assertIn("modal-bulk-tag", html)
            self.assertIn("Bulk Inactivate", html)
            self.assertIn("Bulk Tag", html)

    def test_45_last_3_successful_sweeps_telemetry(self):
        """Tests recording, retrieval, and template rendering of the last 3 successful sweep times for MicroCenter and Registry."""
        from datetime import datetime, timezone, timedelta
        from unittest.mock import patch

        base_time = datetime(2026, 9, 7, 12, 0, 0, tzinfo=timezone.utc)

        with self.app.app_context():
            # 1. Test record_successful_run for MicroCenter
            t1 = (base_time - timedelta(hours=3)).isoformat()
            t2 = (base_time - timedelta(hours=2)).isoformat()
            t3 = (base_time - timedelta(hours=1)).isoformat()
            t4 = base_time.isoformat()

            SystemSetting.record_successful_run("microcenter", dt=base_time - timedelta(hours=3))
            SystemSetting.record_successful_run("microcenter", dt=base_time - timedelta(hours=2))
            SystemSetting.record_successful_run("microcenter", dt=base_time - timedelta(hours=1))
            SystemSetting.record_successful_run("microcenter", dt=base_time)

            recent_mc = SystemSetting.get_recent_successful_runs("microcenter", limit=3)
            self.assertEqual(len(recent_mc), 3)
            self.assertEqual(recent_mc[0], t4)
            self.assertEqual(recent_mc[1], t3)
            self.assertEqual(recent_mc[2], t2)
            self.assertEqual(SystemSetting.get_val("microcenter_last_scan_time"), t4)

            # 2. Test record_successful_run for Registry
            r1 = (base_time - timedelta(hours=6)).isoformat()
            r2 = (base_time - timedelta(hours=4)).isoformat()
            r3 = (base_time - timedelta(hours=2)).isoformat()
            r4 = base_time.isoformat()

            SystemSetting.record_successful_run("registry", dt=base_time - timedelta(hours=6))
            SystemSetting.record_successful_run("registry", dt=base_time - timedelta(hours=4))
            SystemSetting.record_successful_run("registry", dt=base_time - timedelta(hours=2))
            SystemSetting.record_successful_run("registry", dt=base_time)

            recent_reg = SystemSetting.get_recent_successful_runs("registry", limit=3)
            self.assertEqual(len(recent_reg), 3)
            self.assertEqual(recent_reg[0], r4)
            self.assertEqual(recent_reg[1], r3)
            self.assertEqual(recent_reg[2], r2)
            self.assertEqual(SystemSetting.get_val("last_poll_time"), r4)

        # 3. Test GET / renders last 3 successful sweeps
        resp_index = self.client.get("/")
        self.assertEqual(resp_index.status_code, 200)
        index_html = resp_index.data.decode("utf-8")
        self.assertIn("registry-telemetry-status", index_html)
        self.assertIn("LAST 3 SUCCESSFUL SWEEPS:", index_html)
        self.assertIn("#1:", index_html)
        self.assertIn("#2:", index_html)
        self.assertIn("#3:", index_html)
        self.assertIn("EST", index_html)

        # 4. Test GET /microcenter renders last 3 successful sweeps
        resp_mc = self.client.get("/microcenter")
        self.assertEqual(resp_mc.status_code, 200)
        mc_html = resp_mc.data.decode("utf-8")
        self.assertIn("mc-telemetry-status", mc_html)
        self.assertIn("LAST 3 SUCCESSFUL SWEEPS:", mc_html)
        self.assertIn("#1:", mc_html)
        self.assertIn("#2:", mc_html)
        self.assertIn("#3:", mc_html)
        self.assertIn("EST", mc_html)

        # 5. Test API: GET /api/microcenter/items includes recent_scan_times
        resp_items = self.client.get("/api/microcenter/items")
        self.assertEqual(resp_items.status_code, 200)
        items_json = resp_items.get_json()
        self.assertIn("recent_scan_times", items_json)
        self.assertEqual(len(items_json["recent_scan_times"]), 3)
        self.assertEqual(items_json["recent_scan_times"][0], t4)

        # 6. Test API: POST /api/microcenter/sync includes recent_scan_times
        mock_sync_result = {
            "success": True,
            "message": "Synchronized 10 items",
            "total_scanned": 10,
        }
        with patch.object(DealEngine, "sync_microcenter", return_value=mock_sync_result):
            resp_sync = self.client.post("/api/microcenter/sync")
            self.assertEqual(resp_sync.status_code, 200)
            sync_json = resp_sync.get_json()
            self.assertIn("recent_scan_times", sync_json)
            self.assertEqual(len(sync_json["recent_scan_times"]), 3)

        # 7. Test API: GET /api/settings/telemetry includes recent_poll_times
        resp_telem = self.client.get("/api/settings/telemetry")
        self.assertEqual(resp_telem.status_code, 200)
        telem_json = resp_telem.get_json()
        self.assertIn("recent_poll_times", telem_json)
        self.assertEqual(len(telem_json["recent_poll_times"]), 3)
        self.assertEqual(telem_json["recent_poll_times"][0], r4)

        # 8. Test API: POST /api/watchlist/refresh-all records sweep and returns recent_poll_times
        with patch.object(DealEngine, "poll_user_cards", return_value=[]):
            resp_refresh = self.client.post("/api/watchlist/refresh-all")
            self.assertEqual(resp_refresh.status_code, 200)
            refresh_json = resp_refresh.get_json()
            self.assertIn("recent_poll_times", refresh_json)
            self.assertGreaterEqual(len(refresh_json["recent_poll_times"]), 1)

    def test_46_edit_target_response_and_registry_dom_ids(self):
        """Tests that update-target API returns complete payload for in-place UI updates and registry HTML includes expected DOM IDs."""
        user = self.login_as("reg_speed_test@example.com")
        with self.app.app_context():
            card = WatchlistItem(
                user_id=user.id,
                name="Rhystic Study",
                finish="nonfoil",
                target_price=35.00,
                notify_mm_stock=True,
                tag="Commander Staples",
            )
            db.session.add(card)
            db.session.commit()

            vp = VendorPrice(
                watchlist_id=card.id,
                vendor_name="TCGplayer",
                price=30.00,
                in_stock=True,
            )
            db.session.add(vp)
            db.session.commit()
            card_id = card.id

            # 1. Test Registry GET / renders all required in-place update DOM IDs
            resp_index = self.client.get("/")
            self.assertEqual(resp_index.status_code, 200)
            html = resp_index.data.decode("utf-8")
            self.assertIn(f'id="card-row-{card_id}"', html)
            self.assertIn(f'id="card-target-val-{card_id}"', html)
            self.assertIn(f'id="card-lowest-val-{card_id}"', html)
            self.assertIn(f'id="card-deal-banner-container-{card_id}"', html)
            self.assertIn(f'id="card-tag-wrapper-{card_id}"', html)
            self.assertIn(f'id="card-edit-btn-{card_id}"', html)
            self.assertIn('id="watchlist-compact"', html)
            self.assertIn('id="registry-swipe-track"', html)
            self.assertIn('id="watchlist-items-json"', html)
            m_items = re.search(
                r'<script id="watchlist-items-json" type="application/json">(.*?)</script>',
                html,
                re.DOTALL,
            )
            self.assertIsNotNone(m_items)
            payload_ids = [entry["id"] for entry in json.loads(m_items.group(1))]
            self.assertIn(card_id, payload_ids)

            app_js_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "js", "app.js")
            with open(app_js_path, "r", encoding="utf-8") as f:
                app_js = f.read()
            for expected_tpl in (
                'id="compact-card-${item.id}"',
                'id="compact-deal-badge-${item.id}"',
                'id="compact-target-val-${item.id}"',
                'id="compact-lowest-val-${item.id}"',
                'id="compact-edit-btn-${item.id}"',
                'id="swipe-card-slide-${item.id}"',
                'id="swipe-card-box-${item.id}"',
                'id="swipe-target-val-${item.id}"',
                'id="swipe-lowest-val-${item.id}"',
                'id="swipe-deal-banner-container-${item.id}"',
                'id="swipe-edit-btn-${item.id}"',
            ):
                self.assertIn(expected_tpl, app_js)
            self.assertIn('id="kpi-deals-box"', html)
            self.assertIn('id="kpi-deals-count"', html)
            self.assertIn('id="kpi-target-portfolio"', html)
            self.assertIn('id="watchlist-tag-pills-bar"', html)
            self.assertIn('id="btn-edit-target-submit"', html)

            # 2. Test update-target POST returns full updated card object
            resp_update = self.client.post(
                f"/api/watchlist/update-target/{card_id}",
                data=json.dumps({
                    "target_price": 40.00,
                    "notify_mm_stock": False,
                    "tag": "Blue Staples",
                }),
                content_type="application/json",
            )
            self.assertEqual(resp_update.status_code, 200)
            update_json = resp_update.get_json()
            self.assertEqual(update_json["message"], "Target configuration committed.")
            self.assertIn("card", update_json)
            updated_card = update_json["card"]
            self.assertEqual(updated_card["id"], card_id)
            self.assertEqual(updated_card["target_price"], 40.00)
            self.assertFalse(updated_card["notify_mm_stock"])
            self.assertEqual(updated_card["tag"], "Blue Staples")
            self.assertTrue(updated_card["is_deal"])  # 30.00 <= 40.00
            self.assertEqual(updated_card["lowest_price"], 30.00)
            self.assertEqual(updated_card["savings_amount"], 10.00)

    def test_47_card_image_enlarged_overlay_rendering(self):
        """Tests that registry and deals pages render the enlarged card image overlay modal and interactive card image triggers."""
        user = self.login_as("overlay_test@example.com")
        with self.app.app_context():
            card = WatchlistItem(
                user_id=user.id,
                name="Rhystic Study",
                finish="foil",
                set_code="WOT",
                collector_number="25",
                image_uri="https://cards.scryfall.io/normal/front/9/f/9f37c5b6-a59c-45cd-9a99-e9357fe9ea1b.jpg",
                target_price=35.00,
                notify_mm_stock=True,
                tag="Commander",
            )
            db.session.add(card)
            db.session.commit()

            vp = VendorPrice(
                watchlist_id=card.id,
                vendor_name="TCGplayer",
                price=25.00,
                in_stock=True,
            )
            db.session.add(vp)
            db.session.commit()

            # 1. Test Registry GET / renders modal and triggers
            resp_index = self.client.get("/")
            self.assertEqual(resp_index.status_code, 200)
            html_index = resp_index.data.decode("utf-8")

            # Check modal elements in base template
            self.assertIn('id="modal-card-image"', html_index)
            self.assertIn('id="modal-card-image-img"', html_index)
            self.assertIn('id="modal-card-image-name"', html_index)
            self.assertIn('id="modal-card-image-meta"', html_index)
            self.assertIn('id="modal-card-image-finish"', html_index)
            self.assertIn('closeCardImageModal()', html_index)

            # Check registry cards have interactive enlarge trigger attributes
            self.assertIn('onclick="openCardImageOverlay(this)"', html_index)
            self.assertIn('data-card-image="https://cards.scryfall.io/normal/front/9/f/9f37c5b6-a59c-45cd-9a99-e9357fe9ea1b.jpg"', html_index)
            self.assertIn('data-card-name="Rhystic Study"', html_index)
            self.assertIn('data-card-set="WOT"', html_index)
            self.assertIn('data-card-number="25"', html_index)
            self.assertIn('data-card-finish="foil"', html_index)
            self.assertIn('card-thumbnail-interactive', html_index)
            self.assertIn('title="Click to enlarge Rhystic Study"', html_index)

            # 2. Test Deals GET /deals also renders modal and triggers
            resp_deals = self.client.get("/deals")
            self.assertEqual(resp_deals.status_code, 200)
            html_deals = resp_deals.data.decode("utf-8")
            self.assertIn('id="modal-card-image"', html_deals)
            self.assertIn('onclick="openCardImageOverlay(this)"', html_deals)
            self.assertIn('card-thumbnail-interactive', html_deals)

    def test_51_any_finish_functionality(self):
        """Tests that 'Any Finish' functions across Scryfall, Watchlist, and update-target endpoint."""
        with self.app.app_context():
            # 1. Test ScryfallProvider.get_tcgplayer_price with finish="any"
            from providers.scryfall import ScryfallProvider
            sf = ScryfallProvider()
            with patch.object(sf, "get_card_by_id", return_value={
                "name": "Test Card",
                "prices": {"usd": None, "usd_foil": "14.50", "usd_etched": "20.00"},
                "purchase_uris": {"tcgplayer": "https://example.com/tcg"},
            }):
                quote = sf.get_tcgplayer_price("dummy-id", finish="any")
                self.assertIsNotNone(quote)
                self.assertEqual(quote["price"], 14.50)
                self.assertTrue(quote["in_stock"])

            # 2. Test updating target finish via /api/watchlist/update-target/<id>
            user = self.login_as(email="admin@chimera.local", is_admin=True)

            item = WatchlistItem(
                user_id=user.id,
                name="Sol Ring",
                finish="nonfoil",
                target_price=10.0,
            )
            db.session.add(item)
            db.session.commit()
            item_id = item.id

            with patch.object(DealEngine, "poll_card", return_value={"card_name": "Sol Ring"}):
                resp = self.client.post(
                    f"/api/watchlist/update-target/{item_id}",
                    json={"finish": "any", "target_price": 8.50, "notify_mm_stock": True},
                )
                self.assertEqual(resp.status_code, 200)
                data = resp.get_json()
                self.assertEqual(data["card"]["finish"], "any")
                self.assertEqual(data["card"]["target_price"], 8.50)

            refreshed = db.session.get(WatchlistItem, item_id)
            self.assertEqual(refreshed.finish, "any")
            self.assertEqual(refreshed.target_price, 8.50)

    def test_52_mobile_oauth_redirect_flash_and_sw_bypass(self):
        """Tests flashed errors on /login, HTTPS ProxyFix OAuth redirect + SameSite=Lax cookie, and SW nav bypass."""
        with self.client.session_transaction() as sess:
            sess.clear()

        # 1. Invalid OAuth state flashes error and /login renders it
        resp_cb = self.client.get("/auth/google/callback?state=invalid-state&code=abc", follow_redirects=True)
        self.assertEqual(resp_cb.status_code, 200)
        html_cb = resp_cb.data.decode("utf-8")
        self.assertIn("Invalid OAuth state token", html_cb)

        # 2. /auth/google behind HTTPS proxy builds https callback URI and sets SameSite=Lax session cookie
        with patch.dict(self.app.config, {"GOOGLE_CLIENT_ID": "test-google-client-id", "APP_BASE_URL": ""}):
            resp_auth = self.client.get(
                "/auth/google?next=/inventory",
                headers={"X-Forwarded-Proto": "https", "Host": "example.run.app"},
                follow_redirects=False,
            )
        self.assertEqual(resp_auth.status_code, 302)
        location = resp_auth.headers.get("Location", "")
        self.assertIn("https://accounts.google.com/o/oauth2/v2/auth", location)
        self.assertIn("redirect_uri=https%3A%2F%2Fexample.run.app%2Fauth%2Fgoogle%2Fcallback", location)
        set_cookie_headers = resp_auth.headers.getlist("Set-Cookie")
        self.assertTrue(any("SameSite=Lax" in c for c in set_cookie_headers), f"Expected SameSite=Lax in {set_cookie_headers}")

        # 3. /sw.js bypasses navigation & auth requests and disables navigationPreload
        resp_sw = self.client.get("/sw.js")
        self.assertEqual(resp_sw.status_code, 200)
        sw_text = resp_sw.data.decode("utf-8")
        self.assertIn('if (req.mode === "navigate") return;', sw_text)
        self.assertNotIn("navigationPreload.enable()", sw_text)
        self.assertIn("navigationPreload.disable()", sw_text)
        self.assertIn('"/auth/"', sw_text)


if __name__ == "__main__":
    unittest.main()





