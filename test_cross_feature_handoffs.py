"""
Tests for cross-feature 1-click handoffs and URL deep-linking across Chimera:
- Seller Scout deep-linking (?seller=...#scout) & triggers on Watchlist, Priority Deals, Tag Buyout
- Card Add Evaluator deep-linking (?card=..., ?cards=..., ?deck_id=...)
- Buylist Scanner deep-linking (?q=..., ?cards=...)
- Inventory -> Commander deck links, Orders links, Evaluator & Buylist actions
- Orders & Watchlist URL query/tag filtering
- Global Card Image Overlay Modal quick-action container
- /api/watchlist/add returning existing_id on 409 & Timewalked/Add Evaluator Watchlist -> Deal Anchor flow
"""

import os
import unittest
from unittest.mock import patch
from app import create_app
from models import db, User, AllowedEmail, WatchlistItem, VendorPrice


class CrossFeatureHandoffsTestSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "DISCORD_WEBHOOK_URL": "",
            "ADMIN_EMAIL": "handoffs_admin@chimera.local",
        })
        cls.client = cls.app.test_client()
        with cls.app.app_context():
            db.create_all()

    def setUp(self):
        with self.app.app_context():
            db.session.query(VendorPrice).delete()
            db.session.query(WatchlistItem).delete()
            db.session.query(User).delete()
            db.session.query(AllowedEmail).delete()
            db.session.commit()

    def login_as(self, email="handoffs_user@chimera.local", is_admin=False):
        with self.app.app_context():
            allowed = AllowedEmail.get_by_email(email)
            if not allowed:
                allowed = AllowedEmail(email=email, is_admin=is_admin, notes="Test", added_by="TestSuite")
                db.session.add(allowed)
                db.session.commit()
            user = User.query.filter_by(email=email).first()
            if not user:
                user = User(email=email, name="Handoffs Tester", is_admin=is_admin, is_active=True)
                db.session.add(user)
                db.session.commit()
            user_id = user.id

        with self.client.session_transaction() as sess:
            sess["user_id"] = user_id
            sess["user_email"] = email
            sess["is_admin"] = is_admin
        return user_id

    def test_watchlist_add_duplicate_returns_existing_id(self):
        user_id = self.login_as()
        with self.app.app_context():
            existing = WatchlistItem(
                user_id=user_id,
                name="Sol Ring",
                set_code=None,
                finish="nonfoil",
                target_price=1.0,
            )
            db.session.add(existing)
            db.session.commit()
            existing_id = existing.id

        # Any-version duplicate
        resp = self.client.post("/api/watchlist/add", json={"name": "Sol Ring", "is_any_version": True})
        self.assertEqual(resp.status_code, 409)
        data = resp.get_json()
        self.assertIn("error", data)
        self.assertEqual(data.get("existing_id"), existing_id)

        # Specific printing duplicate
        with self.app.app_context():
            spec = WatchlistItem(
                user_id=user_id,
                name="Rhystic Study",
                set_code="WOT",
                collector_number="25",
                finish="foil",
                target_price=40.0,
            )
            db.session.add(spec)
            db.session.commit()
            spec_id = spec.id

        resp2 = self.client.post(
            "/api/watchlist/add",
            json={"name": "Rhystic Study", "set_code": "WOT", "collector_number": "25", "finish": "foil"},
        )
        self.assertEqual(resp2.status_code, 409)
        data2 = resp2.get_json()
        self.assertEqual(data2.get("existing_id"), spec_id)

    def test_watchlist_and_deals_render_seller_scout_and_modal_actions(self):
        user_id = self.login_as()
        with self.app.app_context():
            item = WatchlistItem(
                user_id=user_id,
                name="Esper Sentinel",
                set_code="mh2",
                collector_number="12",
                finish="nonfoil",
                target_price=30.0,
            )
            db.session.add(item)
            db.session.flush()
            db.session.add(
                VendorPrice(
                    watchlist_id=item.id,
                    vendor_name="TCGplayer",
                    price=24.0,
                    in_stock=True,
                    product_url="https://www.tcgplayer.com/product/123456?seller=abc12345",
                )
            )
            db.session.commit()

        # Watchlist page includes direct Seller Scout link and global Card Image Modal actions container
        resp_wl = self.client.get("/?q=Esper+Sentinel")
        self.assertEqual(resp_wl.status_code, 200)
        wl_html = resp_wl.data.decode("utf-8")
        self.assertIn('href="/deals?seller=abc12345&autorun=1#scout"', wl_html)
        self.assertIn('id="modal-card-image-actions"', wl_html)

        # Priority Deals page includes in-page Seller Scout trigger next to winning seller key
        resp_deals = self.client.get("/deals?seller=abc12345&autorun=1")
        self.assertEqual(resp_deals.status_code, 200)
        deals_html = resp_deals.data.decode("utf-8")
        self.assertIn("openSellerInScout('abc12345'", deals_html)

    def test_cross_feature_js_wiring_present(self):
        root = os.path.dirname(os.path.abspath(__file__))

        def read_js(rel_path):
            with open(os.path.join(root, rel_path), "r", encoding="utf-8") as f:
                return f.read()

        seller_scout_js = read_js("static/js/seller_scout.js")
        deals_scanners_js = read_js("static/js/deals_scanners.js")
        tag_buyout_js = read_js("static/js/tag_buyout.js")
        add_eval_js = read_js("static/js/add_evaluator.js")
        buylist_js = read_js("static/js/buylist.js")
        inventory_js = read_js("static/js/inventory.js")
        orders_js = read_js("static/js/orders.js")
        timewalked_js = read_js("static/js/timewalked.js")
        app_js = read_js("static/js/app.js")

        # 1. Seller Scout deep-linking & Tag Buyout scout trigger
        self.assertIn("function initSellerScoutFromUrl()", seller_scout_js)
        self.assertIn("initSellerScoutFromUrl()", deals_scanners_js)
        self.assertIn("openSellerInScout(", tag_buyout_js)

        # 2. Add Evaluator deep-linking + Watchlist -> Deal Anchor upgrade
        self.assertIn("function initAddEvaluatorFromUrl()", add_eval_js)
        self.assertIn("res.existing_id", add_eval_js)
        self.assertIn("/deals?anchor_id=", add_eval_js)

        # 3. Buylist deep-linking
        self.assertIn("function initBuylistFromUrl()", buylist_js)
        self.assertIn("triggerSingleBuylistSearch()", buylist_js)

        # 4. Inventory links -> Commander decks, Orders, Add Evaluator, Buylist
        self.assertIn("/commander?deck_id=", inventory_js)
        self.assertIn("/orders?q=", inventory_js)
        self.assertIn("/add-evaluator?card=", inventory_js)
        self.assertIn("/buylist?q=", inventory_js)

        # 5. Orders URL filtering & Arrival Checklist -> Add Evaluator link
        self.assertIn("function initOrdersFromUrl()", orders_js)
        self.assertIn("/add-evaluator?card=", orders_js)

        # 6. Watchlist URL ?q=/?tag=, Global Card Overlay quick actions, Swipe Scout triggers
        self.assertIn("modal-card-image-actions", app_js)
        self.assertIn("/add-evaluator?card=", app_js)
        self.assertIn("/buylist?q=", app_js)
        self.assertIn('wlParams.get("tag")', app_js)
        self.assertIn("/deals?seller=", app_js)

        # 7. Timewalked clickable binder link + Watchlist -> Deal Anchor
        self.assertIn("/inventory?q=", timewalked_js)
        self.assertIn("async function addTimewalkedSuggestionToWatchlist(btnEl)", timewalked_js)
        self.assertIn("/deals?anchor_id=", timewalked_js)


if __name__ == "__main__":
    unittest.main()
