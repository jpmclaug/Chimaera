"""
Comprehensive Test Suite for WatchlistItem Soft-Inactivation & Reactivation.
Covers single/bulk inactivation, permanent purge, active-only polling/KPI/route
exclusions, Inactive history UI rendering (including when active count is 0),
re-adding previously inactivated cards, reactivation + duplicate conflict checks,
MCP tools, and SQLite schema migration.
"""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, text

from app import create_app, _migrate_db_schema
from deal_engine import DealEngine
from chimera_mcp import execute_mcp_tool
from models import (
    db,
    User,
    AllowedEmail,
    WatchlistItem,
    VendorPrice,
)


class WatchlistInactivateTestSuite(unittest.TestCase):
    """Tests soft-inactivation, history preservation, reactivation, and exclusions."""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "DISCORD_WEBHOOK_URL": "",
            "ADMIN_EMAIL": "inactivate_admin@chimera.local",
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

    def login_as(self, email="user1@chimera.local", is_admin=False):
        with self.app.app_context():
            allowed = AllowedEmail.get_by_email(email)
            if not allowed:
                allowed = AllowedEmail(email=email, is_admin=is_admin, notes="Test", added_by="TestSuite")
                db.session.add(allowed)
                db.session.commit()
            user = User.query.filter_by(email=email).first()
            if not user:
                user = User(email=email, name="Test User", is_admin=is_admin, is_active=True)
                db.session.add(user)
                db.session.commit()
            uid = user.id

        with self.client.session_transaction() as sess:
            sess["user_id"] = uid
            sess["user_email"] = email
        return uid

    def test_single_delete_soft_inactivates_and_preserves_vendor_prices(self):
        uid = self.login_as()
        with self.app.app_context():
            item = WatchlistItem(
                user_id=uid,
                name="Rhystic Study",
                set_code="WOT",
                collector_number="25",
                finish="nonfoil",
                target_price=32.50,
                tag="Commander Staples",
            )
            db.session.add(item)
            db.session.flush()
            vp = VendorPrice(
                watchlist_id=item.id,
                vendor_name="TCGplayer",
                price=34.00,
                in_stock=True,
                product_url="https://tcgplayer.com/example",
            )
            db.session.add(vp)
            db.session.commit()
            item_id = item.id
            vp_id = vp.id

        resp = self.client.delete(f"/api/watchlist/delete/{item_id}")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["inactivated"])
        self.assertEqual(data["inactivated_id"], item_id)
        self.assertEqual(data["card"]["is_active"], False)
        self.assertEqual(data["card"]["inactivated_reason"], "removed")

        with self.app.app_context():
            db_item = db.session.get(WatchlistItem, item_id)
            self.assertIsNotNone(db_item)
            self.assertFalse(db_item.is_active)
            self.assertIsNotNone(db_item.inactivated_at)
            self.assertEqual(db_item.inactivated_reason, "removed")
            self.assertEqual(db_item.target_price, 32.50)
            self.assertEqual(db_item.tag, "Commander Staples")

            db_vp = db.session.get(VendorPrice, vp_id)
            self.assertIsNotNone(db_vp)
            self.assertEqual(db_vp.price, 34.00)

    def test_bulk_delete_soft_inactivates_and_respects_user_isolation(self):
        uid1 = self.login_as("owner1@chimera.local")
        uid2 = self.login_as("owner2@chimera.local")
        # Switch back to owner1
        self.login_as("owner1@chimera.local")

        with self.app.app_context():
            i1 = WatchlistItem(user_id=uid1, name="Sol Ring", target_price=1.50)
            i2 = WatchlistItem(user_id=uid1, name="Arcane Signet", target_price=1.00)
            i_other = WatchlistItem(user_id=uid2, name="Mana Crypt", target_price=80.00)
            db.session.add_all([i1, i2, i_other])
            db.session.commit()
            id1, id2, id_other = i1.id, i2.id, i_other.id

        resp = self.client.post(
            "/api/watchlist/bulk-delete",
            data=json.dumps({"card_ids": [id1, id2, id_other]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["inactivated"])
        self.assertEqual(data["count"], 2)
        self.assertEqual(set(data["inactivated_ids"]), {id1, id2})
        self.assertEqual(len(data["cards"]), 2)

        with self.app.app_context():
            self.assertFalse(db.session.get(WatchlistItem, id1).is_active)
            self.assertFalse(db.session.get(WatchlistItem, id2).is_active)
            self.assertTrue(db.session.get(WatchlistItem, id_other).is_active)

    def test_permanent_delete_single_and_bulk_hard_deletes(self):
        uid = self.login_as()
        with self.app.app_context():
            i1 = WatchlistItem(user_id=uid, name="Force of Will", target_price=60.0)
            i2 = WatchlistItem(user_id=uid, name="Force of Negation", target_price=40.0)
            i3 = WatchlistItem(user_id=uid, name="Pact of Negation", target_price=15.0)
            db.session.add_all([i1, i2, i3])
            db.session.flush()
            vp1 = VendorPrice(watchlist_id=i1.id, vendor_name="TCGplayer", price=65.0, in_stock=True)
            vp2 = VendorPrice(watchlist_id=i2.id, vendor_name="TCGplayer", price=45.0, in_stock=True)
            db.session.add_all([vp1, vp2])
            db.session.commit()
            id1, id2, id3 = i1.id, i2.id, i3.id
            vp1_id, vp2_id = vp1.id, vp2.id

        # Single permanent delete
        r1 = self.client.delete(f"/api/watchlist/delete/{id1}?permanent=1")
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.get_json()["permanent"])

        # Bulk permanent delete
        r2 = self.client.post(
            "/api/watchlist/bulk-delete",
            data=json.dumps({"card_ids": [id2], "permanent": True}),
            content_type="application/json",
        )
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.get_json()["permanent"])

        with self.app.app_context():
            self.assertIsNone(db.session.get(WatchlistItem, id1))
            self.assertIsNone(db.session.get(VendorPrice, vp1_id))
            self.assertIsNone(db.session.get(WatchlistItem, id2))
            self.assertIsNone(db.session.get(VendorPrice, vp2_id))
            self.assertIsNotNone(db.session.get(WatchlistItem, id3))

    def test_inactive_items_excluded_from_views_kpis_polling_tags_and_visible_in_history(self):
        uid = self.login_as()
        with self.app.app_context():
            active_item = WatchlistItem(
                user_id=uid,
                name="Active Card",
                target_price=10.0,
                tag="ActiveTag",
            )
            inactive_item = WatchlistItem(
                user_id=uid,
                name="Archived Card",
                target_price=5.0,
                tag="ArchivedTag",
            )
            inactive_item.inactivate(reason="removed")
            db.session.add_all([active_item, inactive_item])
            db.session.flush()
            db.session.add(VendorPrice(watchlist_id=active_item.id, vendor_name="TCGplayer", price=8.0, in_stock=True))
            db.session.add(VendorPrice(watchlist_id=inactive_item.id, vendor_name="TCGplayer", price=3.0, in_stock=True))
            db.session.commit()
            active_id = active_item.id
            inactive_id = inactive_item.id

            user_obj = db.session.get(User, uid)
            self.assertEqual(user_obj.card_count, 1)

        # Dashboard renders active only in main grid, inactive in inactive json
        resp_idx = self.client.get("/")
        self.assertEqual(resp_idx.status_code, 200)
        html = resp_idx.data.decode("utf-8")
        self.assertIn("btn-status-inactive", html)
        self.assertIn("watchlist-inactive-panel", html)
        self.assertIn("Archived Card", html)
        self.assertIn("Active Card", html)

        # Deals page excludes inactive deal
        resp_deals = self.client.get("/deals")
        self.assertEqual(resp_deals.status_code, 200)
        deals_html = resp_deals.data.decode("utf-8")
        self.assertIn("Active Card", deals_html)
        self.assertNotIn("Archived Card", deals_html)

        # Tags endpoint excludes inactive tag
        resp_tags = self.client.get("/api/watchlist/tags")
        self.assertEqual(resp_tags.status_code, 200)
        self.assertEqual(resp_tags.get_json()["tags"], ["ActiveTag"])

        # IDs endpoint excludes inactive item
        resp_ids = self.client.get("/api/watchlist/ids")
        self.assertEqual(resp_ids.status_code, 200)
        self.assertEqual(resp_ids.get_json()["item_ids"], [active_id])

        # Refresh single inactive item returns 400
        resp_ref = self.client.post(f"/api/watchlist/refresh/{inactive_id}")
        self.assertEqual(resp_ref.status_code, 400)

        # Inactive API returns only inactive item
        resp_inact = self.client.get("/api/watchlist/inactive")
        self.assertEqual(resp_inact.status_code, 200)
        inact_data = resp_inact.get_json()
        self.assertEqual(inact_data["count"], 1)
        self.assertEqual(inact_data["items"][0]["id"], inactive_id)

        # DealEngine polling skips inactive items
        engine = DealEngine()
        with self.app.app_context(), patch.object(engine, "_scrape_single_target", return_value={}) as mock_scrape:
            engine.poll_all_cards(notify=False)
            self.assertEqual(mock_scrape.call_count, 1)
            self.assertEqual(mock_scrape.call_args[0][0]["id"], active_id)

            mock_scrape.reset_mock()
            a_obj = db.session.get(WatchlistItem, active_id)
            i_obj = db.session.get(WatchlistItem, inactive_id)
            with patch.object(engine, "poll_card", return_value={}) as mock_poll_card:
                engine.poll_user_cards([a_obj, i_obj], notify=False)
                self.assertEqual(mock_poll_card.call_count, 1)
                self.assertEqual(mock_poll_card.call_args[0][0].id, active_id)

        # Even with 0 active items, `/` still renders the Inactive switcher & panel
        self.client.delete(f"/api/watchlist/delete/{active_id}")
        resp_empty_active = self.client.get("/")
        self.assertEqual(resp_empty_active.status_code, 200)
        empty_html = resp_empty_active.data.decode("utf-8")
        self.assertIn("watchlist-inactive-panel", empty_html)
        self.assertIn("watchlist-inactive-items-json", empty_html)
        self.assertIn("Archived Card", empty_html)

    def test_readd_inactivated_card_succeeds_without_conflict(self):
        uid = self.login_as()
        with self.app.app_context():
            old = WatchlistItem(user_id=uid, name="Lightning Bolt", finish="nonfoil", target_price=1.00)
            old.inactivate(reason="removed")
            db.session.add(old)
            db.session.commit()
            old_id = old.id

        with patch("providers.scryfall.ScryfallProvider.get_card_named", return_value={"id": "sf-bolt", "name": "Lightning Bolt"}), \
             patch("deal_engine.DealEngine.poll_card", return_value={}):
            resp = self.client.post(
                "/api/watchlist/add",
                data=json.dumps({
                    "name": "Lightning Bolt",
                    "is_any_version": True,
                    "finish": "nonfoil",
                    "target_price": 2.00,
                }),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 201)
        new_id = resp.get_json()["card"]["id"]
        self.assertNotEqual(new_id, old_id)

        with self.app.app_context():
            self.assertFalse(db.session.get(WatchlistItem, old_id).is_active)
            self.assertTrue(db.session.get(WatchlistItem, new_id).is_active)

    def test_reactivate_single_and_bulk_and_duplicate_conflict(self):
        uid = self.login_as()
        with self.app.app_context():
            i1 = WatchlistItem(user_id=uid, name="Demonic Tutor", finish="nonfoil", target_price=35.0)
            i1.inactivate(reason="removed")
            i2 = WatchlistItem(user_id=uid, name="Vampiric Tutor", finish="nonfoil", target_price=30.0)
            i2.inactivate(reason="acquired")
            i_dup_inact = WatchlistItem(user_id=uid, name="Sol Ring", finish="nonfoil", target_price=1.0)
            i_dup_inact.inactivate(reason="removed")
            i_dup_act = WatchlistItem(user_id=uid, name="Sol Ring", finish="nonfoil", target_price=1.5)
            db.session.add_all([i1, i2, i_dup_inact, i_dup_act])
            db.session.commit()
            id1, id2, id_dup = i1.id, i2.id, i_dup_inact.id

        # Duplicate conflict -> 409
        r_conflict = self.client.post(f"/api/watchlist/reactivate/{id_dup}")
        self.assertEqual(r_conflict.status_code, 409)

        # Single reactivate -> 200
        r_ok = self.client.post(f"/api/watchlist/reactivate/{id1}")
        self.assertEqual(r_ok.status_code, 200)
        self.assertTrue(r_ok.get_json()["card"]["is_active"])

        # Bulk reactivate (id2 succeeds, id_dup skipped)
        r_bulk = self.client.post(
            "/api/watchlist/bulk-reactivate",
            data=json.dumps({"card_ids": [id2, id_dup]}),
            content_type="application/json",
        )
        self.assertEqual(r_bulk.status_code, 200)
        bulk_data = r_bulk.get_json()
        self.assertEqual(bulk_data["reactivated_ids"], [id2])
        self.assertEqual(len(bulk_data["skipped"]), 1)

        with self.app.app_context():
            it1 = db.session.get(WatchlistItem, id1)
            it2 = db.session.get(WatchlistItem, id2)
            self.assertTrue(it1.is_active)
            self.assertIsNone(it1.inactivated_at)
            self.assertIsNone(it1.inactivated_reason)
            self.assertTrue(it2.is_active)

    def test_mcp_get_watchlist_status_and_soft_reconcile(self):
        uid = self.login_as("mcp_inact@chimera.local")
        with self.app.app_context():
            user = db.session.get(User, uid)
            a1 = WatchlistItem(user_id=uid, name="Black Lotus", target_price=1000.0)
            i1 = WatchlistItem(user_id=uid, name="Ancestral Recall", target_price=500.0)
            i1.inactivate(reason="removed")
            db.session.add_all([a1, i1])
            db.session.commit()

            res_default_raw = execute_mcp_tool(user, "get_watchlist", {})
            res_default = json.loads(res_default_raw["content"][0]["text"])
            self.assertEqual(res_default["summary"]["total_matching"], 1)
            self.assertEqual(res_default["summary"]["inactive_count"], 1)
            self.assertEqual([c["name"] for c in res_default["watchlist"]], ["Black Lotus"])

            res_inactive_raw = execute_mcp_tool(user, "get_watchlist", {"status": "inactive"})
            res_inactive = json.loads(res_inactive_raw["content"][0]["text"])
            self.assertEqual(res_inactive["summary"]["total_matching"], 1)
            self.assertEqual([c["name"] for c in res_inactive["watchlist"]], ["Ancestral Recall"])

            res_all_raw = execute_mcp_tool(user, "get_watchlist", {"status": "all"})
            res_all = json.loads(res_all_raw["content"][0]["text"])
            self.assertEqual(res_all["summary"]["total_matching"], 2)

            # Reconcile Black Lotus -> soft-inactivated
            rec_raw = execute_mcp_tool(user, "reconcile_watchlist", {"cards": ["Black Lotus"]})
            rec = json.loads(rec_raw["content"][0]["text"])
            self.assertTrue(rec["success"])
            self.assertEqual(rec["removed_count"], 1)
            db_a1 = db.session.get(WatchlistItem, a1.id)
            self.assertIsNotNone(db_a1)
            self.assertFalse(db_a1.is_active)
            self.assertEqual(db_a1.inactivated_reason, "reconciled")

    def test_sqlite_migration_adds_inactivation_columns(self):
        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            eng = create_engine(f"sqlite:///{db_path}")
            with eng.connect() as conn:
                conn.execute(text("""
                    CREATE TABLE watchlist_item (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER,
                        name VARCHAR(255) NOT NULL,
                        scryfall_id VARCHAR(64),
                        set_code VARCHAR(10),
                        collector_number VARCHAR(20),
                        image_uri TEXT,
                        finish VARCHAR(20) DEFAULT 'nonfoil',
                        target_price FLOAT,
                        notify_mm_stock BOOLEAN DEFAULT 1 NOT NULL,
                        created_at DATETIME
                    )
                """))
                conn.execute(text("CREATE TABLE vendor_price (id INTEGER PRIMARY KEY AUTOINCREMENT, watchlist_id INTEGER NOT NULL, vendor_name VARCHAR(50) NOT NULL, price FLOAT NOT NULL)"))
                conn.execute(text("CREATE TABLE user (id INTEGER PRIMARY KEY AUTOINCREMENT, email VARCHAR(255) NOT NULL)"))
                conn.execute(text("CREATE TABLE system_setting (key VARCHAR(50) PRIMARY KEY, value TEXT, updated_at DATETIME)"))
                conn.execute(text("INSERT INTO watchlist_item (name) VALUES ('Legacy Card')"))
                conn.commit()
            eng.dispose()

            migrated_app = create_app({
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
                "SQLALCHEMY_ENGINE_OPTIONS": {},
            })
            _migrate_db_schema(migrated_app)
            with migrated_app.app_context():
                cols = [
                    r[1]
                    for r in db.session.execute(text("PRAGMA table_info(watchlist_item)")).fetchall()
                ]
                self.assertIn("is_active", cols)
                self.assertIn("inactivated_at", cols)
                self.assertIn("inactivated_reason", cols)
                row = db.session.execute(text("SELECT is_active FROM watchlist_item WHERE name='Legacy Card'")).fetchone()
                self.assertEqual(row[0], 1)
                db.engine.dispose()
        finally:
            if os.path.exists(db_path):
                try:
                    os.remove(db_path)
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
