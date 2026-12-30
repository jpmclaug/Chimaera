"""
Regression test suite for Neon PostgreSQL compute-cost & query optimizations.
"""

import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from sqlalchemy import event

from app import create_app, _migrate_db_schema, _SCHEMA_MIGRATION_VERSION
from deal_engine import DealEngine
from inventory_manager import InventoryManager, _enrichment_status, _enrichment_lock, _status_cache
from models import (
    ActivityLog,
    AllowedEmail,
    MicrocenterHistory,
    MicrocenterItem,
    SystemSetting,
    User,
    UserInventoryCard,
    VendorPrice,
    WatchlistItem,
    db,
)
from providers.microcenter import MicrocenterProvider
from providers.scryfall import ScryfallProvider


class NeonCostOptimizationsTestSuite(unittest.TestCase):
    """Tests for boot DB skipping, auth/inventory/settings caching, and decoupled scraping."""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app(
            {
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_ENGINE_OPTIONS": {},
                "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/123456/testtoken",
                "ADMIN_EMAIL": "neon_admin@chimera.local",
                "ENABLE_USER_AUTH_CACHE_IN_TESTS": True,
                "ENABLE_INVENTORY_CACHE_IN_TESTS": True,
            }
        )
        cls.client = cls.app.test_client()
        with cls.app.app_context():
            db.create_all()

    def setUp(self):
        with self.app.app_context():
            db.session.query(VendorPrice).delete()
            db.session.query(WatchlistItem).delete()
            db.session.query(UserInventoryCard).delete()
            db.session.query(MicrocenterHistory).delete()
            db.session.query(MicrocenterItem).delete()
            db.session.query(ActivityLog).delete()
            db.session.query(SystemSetting).delete()
            db.session.query(User).delete()
            db.session.query(AllowedEmail).delete()
            db.session.commit()
            SystemSetting.invalidate_cache()
            self.app._invalidate_user_cache()
            with _enrichment_lock:
                _enrichment_status.clear()
                _status_cache.clear()

    def _login(self, email="neon_user@chimera.local", is_admin=True):
        with self.app.app_context():
            if not AllowedEmail.get_by_email(email):
                db.session.add(
                    AllowedEmail(email=email, is_admin=is_admin, notes="Neon Test", added_by="TestSuite")
                )
                db.session.commit()
            user = User.query.filter_by(email=email).first()
            if not user:
                user = User(email=email, name="Neon Tester", is_admin=is_admin, is_active=True)
                db.session.add(user)
                db.session.commit()
            uid = user.id

        with self.client.session_transaction() as sess:
            sess["user_id"] = uid
            sess["user_email"] = email
            sess["is_admin"] = is_admin
        return uid

    def _count_queries(self):
        """Context manager counting SQL statements executed against self.app's db.engine."""
        counter = {"count": 0, "statements": []}

        class _Ctx:
            def __init__(self, app):
                self.app = app

            def _listener(self, conn, cursor, statement, parameters, context, executemany):
                counter["count"] += 1
                counter["statements"].append(statement)

            def __enter__(self):
                with self.app.app_context():
                    event.listen(db.engine, "before_cursor_execute", self._listener)
                return counter

            def __exit__(self, exc_type, exc_val, exc_tb):
                with self.app.app_context():
                    event.remove(db.engine, "before_cursor_execute", self._listener)

        return _Ctx(self.app)

    def test_01_healthz_is_db_free_and_boot_flag_skips_migrations(self):
        """/healthz performs 0 DB queries; RUN_DB_MIGRATIONS_ON_BOOT=False skips boot create_all/migrate."""
        with self._count_queries() as q:
            resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"status": "ok"})
        self.assertEqual(q["count"], 0, f"Expected 0 queries on /healthz, got: {q['statements']}")

        with patch("app.db.create_all") as mock_create, patch("app._migrate_db_schema") as mock_mig:
            boot_app = create_app(
                {
                    "TESTING": False,
                    "RUN_DB_MIGRATIONS_ON_BOOT": False,
                    "AUTO_RESUME_ENRICHMENT_ON_BOOT": False,
                    "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                    "SQLALCHEMY_ENGINE_OPTIONS": {},
                }
            )
            mock_create.assert_not_called()
            mock_mig.assert_not_called()
            self.assertIsNotNone(boot_app)

    def test_02_migrate_fast_path_skips_bootstrap_queries(self):
        """When schema_migration_version matches, _migrate_db_schema only runs the 1 version-check query."""
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        try:
            db_uri = f"sqlite:///{tmp.name}"
            boot_app = create_app(
                {
                    "TESTING": False,
                    "RUN_DB_MIGRATIONS_ON_BOOT": True,
                    "AUTO_RESUME_ENRICHMENT_ON_BOOT": False,
                    "SQLALCHEMY_DATABASE_URI": db_uri,
                    "SQLALCHEMY_ENGINE_OPTIONS": {},
                    "ADMIN_EMAIL": "fastpath_admin@chimera.local",
                }
            )
            with boot_app.app_context():
                ver = SystemSetting.get_val("schema_migration_version")
                self.assertEqual(ver, _SCHEMA_MIGRATION_VERSION)

                stmts = []

                def _listen(conn, cursor, statement, parameters, context, executemany):
                    stmts.append(statement)

                event.listen(db.engine, "before_cursor_execute", _listen)
                try:
                    _migrate_db_schema(boot_app)
                finally:
                    event.remove(db.engine, "before_cursor_execute", _listen)

                self.assertEqual(len(stmts), 1, f"Expected only 1 version check query, got: {stmts}")
                self.assertIn("system_setting", stmts[0].lower())
                db.session.remove()
                db.engine.dispose()
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass

    def test_03_user_auth_cache_hits_and_invalidation(self):
        """User auth TTL cache eliminates DB queries on non-DB endpoints and invalidates on updates."""
        uid = self._login()

        with patch.object(ScryfallProvider, "autocomplete", return_value=["Sol Ring"]):
            # First call warms cache
            r1 = self.client.get("/api/scryfall/autocomplete?q=sol")
            self.assertEqual(r1.status_code, 200)

            # Subsequent calls should hit 0 DB queries
            with self._count_queries() as q:
                r2 = self.client.get("/api/scryfall/autocomplete?q=sol")
                r3 = self.client.get("/api/watchlist/refresh-status")
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(q["count"], 0, f"Expected 0 DB queries with cached auth, got: {q['statements']}")

        # Mutate webhook -> invalidates cache immediately
        r_wh = self.client.post(
            "/api/user/settings/webhook",
            json={"discord_webhook_url": "https://discord.com/api/webhooks/999/xyz"},
        )
        self.assertEqual(r_wh.status_code, 200)
        self.assertNotIn(uid, self.app._user_auth_cache)

        # Verify updated webhook is reflected
        r_set = self.client.get("/api/user/settings")
        self.assertEqual(r_set.status_code, 200)
        self.assertEqual(r_set.get_json()["discord_webhook_url"], "https://discord.com/api/webhooks/999/xyz")

        # Token regeneration invalidates cache
        r_tok = self.client.post("/api/user/regenerate-token")
        self.assertEqual(r_tok.status_code, 200)
        self.assertNotIn(uid, self.app._user_auth_cache)

        # Admin status toggle invalidates target user's cache
        other_uid = self._login(email="other_neon@chimera.local", is_admin=False)
        # Re-login as admin
        self._login(email="neon_user@chimera.local", is_admin=True)
        # Put other_uid in cache manually to verify toggle evicts it
        with self.app.app_context():
            self.app._user_auth_cache[other_uid] = (9999999999.0, object())
        r_tog = self.client.post(f"/api/admin/users/toggle-status/{other_uid}")
        self.assertEqual(r_tog.status_code, 200)
        self.assertNotIn(other_uid, self.app._user_auth_cache)

        # Logout invalidates current user's cache
        r_warm = self.client.get("/api/watchlist/refresh-status")
        self.assertEqual(r_warm.status_code, 200)
        self.assertIn(uid, self.app._user_auth_cache)
        r_out = self.client.get("/logout")
        self.assertEqual(r_out.status_code, 302)
        self.assertNotIn(uid, self.app._user_auth_cache)

    def test_04_poll_all_cards_decoupled_scrape_and_bulk_commit(self):
        """DealEngine.poll_all_cards runs 0 DB queries during HTTP scraping and commits once in Phase 3."""
        uid = self._login()
        with self.app.app_context():
            single = WatchlistItem(
                user_id=uid,
                name="Rhystic Study",
                target_price=35.0,
                finish="nonfoil",
                notify_mm_stock=True,
            )
            sealed = WatchlistItem(
                user_id=uid,
                name="Foundations Play Booster Box",
                target_price=130.0,
                finish="sealed",
                tcgplayer_product_id=551000,
            )
            db.session.add_all([single, sealed])
            db.session.flush()
            db.session.add(
                VendorPrice(
                    watchlist_id=single.id,
                    vendor_name="Mighty Meeple",
                    price=40.0,
                    in_stock=False,
                )
            )
            db.session.commit()

            engine = DealEngine(app=self.app)
            scrape_db_queries = []

            def _fake_cheapest(name, finish="nonfoil"):
                # Verify zero SQL calls occur during scraping
                scrape_db_queries.append(("scryfall", len(scrape_statements)))
                return {
                    "vendor_name": "TCGplayer",
                    "price": 38.0,
                    "condition": "NM",
                    "in_stock": True,
                    "product_url": "https://tcgplayer.com/rhystic",
                }

            def _fake_mm(*args, **kwargs):
                scrape_db_queries.append(("mm", len(scrape_statements)))
                return {
                    "vendor_name": "Mighty Meeple",
                    "price": 32.0,
                    "condition": "NM",
                    "in_stock": True,
                    "product_url": "https://mightymeeple.com/rhystic",
                }

            def _fake_sealed_tcg(*args, **kwargs):
                scrape_db_queries.append(("tcg_sealed", len(scrape_statements)))
                return {
                    "price": 120.0,
                    "market_price": 140.0,
                    "in_stock": True,
                    "condition": "Unopened",
                    "product_url": "https://tcgplayer.com/fdn-box",
                }

            scrape_statements = []
            in_scrape = {"active": False}

            def _listen(conn, cursor, statement, parameters, context, executemany):
                if in_scrape["active"]:
                    scrape_statements.append(statement)

            orig_prefetch = engine._prefetch_scryfall_batch_targets

            def _wrapped_prefetch(targets):
                in_scrape["active"] = True
                return orig_prefetch(targets)

            commit_count = {"n": 0}
            orig_commit = db.session.commit

            def _wrapped_commit():
                if in_scrape["active"]:
                    in_scrape["active"] = False
                commit_count["n"] += 1
                return orig_commit()

            event.listen(db.engine, "before_cursor_execute", _listen)
            try:
                from contextlib import ExitStack
                with ExitStack() as stack:
                    for cm in (
                        patch.object(engine, "_prefetch_scryfall_batch_targets", side_effect=_wrapped_prefetch),
                        patch.object(db.session, "commit", side_effect=_wrapped_commit),
                        patch.object(engine.scryfall, "get_cards_collection", return_value=({}, [])),
                        patch.object(engine.scryfall, "get_cheapest_tcgplayer_price", side_effect=_fake_cheapest),
                        patch.object(engine.mightymeeple, "search_card", side_effect=_fake_mm),
                        patch.object(engine.ebay, "search_card", return_value=None),
                        patch.object(engine.cardkingdom_singles, "search_card", return_value=None),
                        patch.object(engine.starcitygames, "search_card", return_value=None),
                        patch.object(engine.coolstuffinc, "search_card", return_value=None),
                        patch.object(engine.getsomegame, "search_card", return_value=None),
                        patch.object(engine.twistoffategames, "search_card", return_value=None),
                        patch.object(engine.manapool, "search_card", return_value=None),
                        patch.object(engine.tcgplayer_sealed, "poll_sealed_product", side_effect=_fake_sealed_tcg),
                        patch.object(engine.cardkingdom_sealed, "find_offer", return_value=None),
                        patch.object(engine.starcitygames, "find_offer", return_value=None),
                        patch.object(engine.coolstuffinc, "find_offer", return_value=None),
                        patch.object(engine.getsomegame, "find_offer", return_value=None),
                        patch.object(engine.manapool, "find_offer", return_value=None),
                        patch.object(engine.shopify_catalog, "find_offers", return_value={"best_trusted": None, "best_unverified": None}),
                        patch.object(engine.shopify_catalog, "find_single_offers", return_value={"best_trusted": None, "best_unverified": None}),
                    ):
                        stack.enter_context(cm)
                    mock_mm_alert = stack.enter_context(patch.object(engine, "send_discord_mm_stock_alert"))
                    mock_deal_alert = stack.enter_context(patch.object(engine, "send_discord_deal_alert"))
                    summary = engine.poll_all_cards(notify=True)
            finally:
                event.remove(db.engine, "before_cursor_execute", _listen)

            # Verify zero SQL calls happened during any scraper call
            self.assertEqual(len(scrape_db_queries), 3)
            self.assertTrue(all(c == 0 for _, c in scrape_db_queries), f"Scrape queries: {scrape_db_queries}")
            # Phase 3 does 1 bulk commit for all cards + 1 SystemSetting.set_many + 1 ActivityLog = 3 commits total
            self.assertEqual(commit_count["n"], 3)
            self.assertEqual(len(summary), 2)
            self.assertEqual(mock_mm_alert.call_count, 1)
            self.assertEqual(mock_deal_alert.call_count, 2)
            self.assertEqual(SystemSetting.get_val("last_poll_count"), "2")
            self.assertEqual(SystemSetting.get_val("last_poll_deals"), "2")

    def test_05_inventory_cross_request_cache_and_invalidation(self):
        """InventoryManager.get_owned_maps caches across `/` and `/deals` and invalidates on writes."""
        uid = self._login()
        with self.app.app_context():
            inv = UserInventoryCard(user_id=uid, name="Sol Ring", quantity=2, binder_name="Main Binder")
            w = WatchlistItem(user_id=uid, name="Sol Ring", target_price=5.0, type_line="Artifact", color_identity="")
            db.session.add_all([inv, w])
            db.session.commit()
            InventoryManager.bump_inventory_version(uid)

        # First `/` load warms inventory cache
        r1 = self.client.get("/")
        self.assertEqual(r1.status_code, 200)
        self.assertIn("IN BINDER (2)", r1.get_data(as_text=True))

        # Second `/` and `/deals` must NOT query user_inventory_card
        with self._count_queries() as q:
            r2 = self.client.get("/")
            r3 = self.client.get("/deals")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r3.status_code, 200)
        inv_queries = [s for s in q["statements"] if "user_inventory_card" in s.lower()]
        self.assertEqual(inv_queries, [], f"Expected 0 user_inventory_card queries on cached hits, got: {inv_queries}")

        # Delete card from inventory -> invalidates cache
        with self.app.app_context():
            card_id = UserInventoryCard.query.filter_by(user_id=uid).first().id
        r_del = self.client.delete(f"/api/inventory/card/{card_id}")
        self.assertEqual(r_del.status_code, 200)

        r4 = self.client.get("/")
        self.assertEqual(r4.status_code, 200)
        self.assertNotIn("IN BINDER (2)", r4.get_data(as_text=True))

    def test_06_enrichment_status_ttl_and_running_bypass(self):
        """get_enrichment_status uses 15s TTL and avoids DB scans while a job is running."""
        uid = self._login()
        with self.app.app_context():
            db.session.add(UserInventoryCard(user_id=uid, name="Brainstorm", quantity=1))
            db.session.commit()

        # First call populates cache
        s1 = self.client.get("/api/inventory/enrich/status")
        self.assertEqual(s1.status_code, 200)

        # Simulate active running job
        with _enrichment_lock:
            _enrichment_status[uid] = {
                "is_running": True,
                "total": 100,
                "processed": 42,
                "updated": 40,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "finished_at": None,
                "error": None,
            }

        with self._count_queries() as q:
            s2 = self.client.get("/api/inventory/enrich/status")
        self.assertEqual(s2.status_code, 200)
        data = s2.get_json()
        self.assertTrue(data["is_running"])
        self.assertEqual(data["job_processed"], 42)
        self.assertEqual(data["percent"], 42.0)
        inv_queries = [s for s in q["statements"] if "user_inventory_card" in s.lower()]
        self.assertEqual(inv_queries, [])

    def test_07_microcenter_skips_redundant_failure_writes_and_batches_telemetry(self):
        """MicrocenterProvider skips duplicate Failed writes and preloads items/history."""
        with self.app.app_context():
            provider = MicrocenterProvider(store_id="175", store_name="Charlotte")
            with patch.object(provider, "scrape_charlotte_inventory", return_value=[]):
                res1 = provider.sync_inventory(notify=False)
                self.assertFalse(res1["success"])
                self.assertTrue((SystemSetting.get_val("microcenter_last_scan_status") or "").startswith("Failed:"))

                with self._count_queries() as q:
                    res2 = provider.sync_inventory(notify=False)
                self.assertFalse(res2["success"])
                write_stmts = [
                    s for s in q["statements"]
                    if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                ]
                self.assertEqual(write_stmts, [], f"Expected 0 DB writes on repeat failure, got: {write_stmts}")

    def test_08_system_setting_ttl_and_batch_record_successful_run(self):
        """SystemSetting cache TTL is >= 300s and record_successful_run batches updates."""
        self.assertGreaterEqual(SystemSetting._CACHE_TTL, 300.0)
        with self.app.app_context():
            now = datetime.now(timezone.utc)
            SystemSetting.record_successful_run(
                "registry",
                dt=now,
                extra_updates={"last_poll_count": 5, "last_poll_deals": 1},
            )
            self.assertEqual(SystemSetting.get_val("last_poll_count"), "5")
            self.assertEqual(SystemSetting.get_val("last_poll_deals"), "1")
            self.assertEqual(SystemSetting.get_val("last_poll_time"), now.isoformat())


if __name__ == "__main__":
    unittest.main()
