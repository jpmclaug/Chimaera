"""
Unit & Integration Tests for Get Some Game Provider (TCGplayer Pro Storefront),
DealEngine polling/alerts, Flask toggle/cadence/deals routes, and Tag Buyout Optimizer.
"""

import json
import unittest
from unittest.mock import MagicMock, patch

from app import create_app
from deal_engine import DealEngine
from models import AllowedEmail, SystemSetting, User, VendorPrice, WatchlistItem, db
from providers.getsomegame import GetSomeGameProvider


class GetSomeGameProviderUnitTests(unittest.TestCase):
    def setUp(self):
        GetSomeGameProvider.clear_shared_cache()

    def test_gsg_any_version_singles_finish_condition_and_caching(self):
        mock_session = MagicMock()

        search_resp = MagicMock(status_code=200)
        search_resp.json.return_value = {
            "products": {
                "totalItems": 2,
                "items": [
                    {
                        "id": 559736,
                        "name": "Sol Ring",
                        "lowestPrice": 1.65,
                        "setName": "Commander: Bloomburrow",
                        "setUrlName": "commander-bloomburrow",
                        "productLineUrlName": "magic",
                        "productUrlName": "sol-ring",
                    },
                    {
                        "id": 285795,
                        "name": "Sol Ring (249)",
                        "lowestPrice": 1.64,
                        "setName": "Universes Beyond: Warhammer 40,000",
                        "setUrlName": "universes-beyond-warhammer-40000",
                        "productLineUrlName": "magic",
                        "productUrlName": "sol-ring-249",
                    },
                ],
            }
        }

        skus_resp = MagicMock(status_code=200)
        skus_resp.json.return_value = [
            {
                "productId": 559736,
                "skus": [
                    {
                        "skuId": 8049630,
                        "conditionName": "Near Mint",
                        "languageName": "English",
                        "price": 1.65,
                        "quantity": 2,
                        "isFoil": False,
                    },
                    {
                        "skuId": 8049631,
                        "conditionName": "Near Mint",
                        "languageName": "English",
                        "price": 4.99,
                        "quantity": 1,
                        "isFoil": True,
                    },
                ],
            },
            {
                "productId": 285795,
                "skus": [
                    {
                        "skuId": 5809498,
                        "conditionName": "Lightly Played",
                        "languageName": "English",
                        "price": 1.50,
                        "quantity": 3,
                        "isFoil": False,
                    },
                    {
                        "skuId": 5809499,
                        "conditionName": "Near Mint",
                        "languageName": "Japanese",
                        "price": 0.99,
                        "quantity": 5,
                        "isFoil": False,
                    },
                ],
            },
        ]

        mock_session.post.return_value = search_resp
        mock_session.get.return_value = skus_resp

        provider = GetSomeGameProvider(session=mock_session, cache_ttl_seconds=600, use_shared_cache=False)

        # Any-version nonfoil should pick $1.50 English LP (skipping $0.99 Japanese)
        nf = provider.search_card("Sol Ring", finish="nonfoil", is_any_version=True)
        self.assertEqual(nf["vendor_name"], "Get Some Game")
        self.assertTrue(nf["in_stock"])
        self.assertEqual(nf["price"], 1.50)
        self.assertEqual(nf["condition"], "LP")
        self.assertEqual(nf["qty_retail"], 3)
        self.assertEqual(
            nf["product_url"],
            "https://getsomegame.tcgplayerpro.com/catalog/magic/universes-beyond-warhammer-40000/sol-ring-249/285795",
        )

        # Second call for foil hits local TTL cache (no extra HTTP requests)
        foil = provider.search_card("Sol Ring", finish="foil", is_any_version=True)
        self.assertTrue(foil["in_stock"])
        self.assertEqual(foil["price"], 4.99)
        self.assertEqual(foil["condition"], "NM")
        self.assertEqual(mock_session.post.call_count, 1)
        self.assertEqual(mock_session.get.call_count, 1)

    def test_gsg_exact_tcgplayer_id_lookup_and_oos(self):
        mock_session = MagicMock()

        sku_hit_resp = MagicMock(status_code=200)
        sku_hit_resp.json.return_value = [
            {
                "productId": 559736,
                "skus": [
                    {
                        "conditionName": "Near Mint",
                        "languageName": "English",
                        "price": 1.65,
                        "quantity": 2,
                        "isFoil": False,
                    }
                ],
            }
        ]
        detail_resp = MagicMock(status_code=200)
        detail_resp.json.return_value = {
            "id": 559736,
            "name": "Sol Ring",
            "setName": "Commander: Bloomburrow",
            "setUrlName": "commander-bloomburrow",
            "productLineUrlName": "magic",
            "productUrlName": "sol-ring",
        }
        mock_session.get.side_effect = [sku_hit_resp, detail_resp]

        provider = GetSomeGameProvider(session=mock_session, cache_ttl_seconds=600, use_shared_cache=False)
        hit = provider.search_card(
            "Sol Ring",
            set_name="Bloomburrow Commander",
            set_code="BLC",
            finish="nonfoil",
            is_any_version=False,
            tcgplayer_id=559736,
        )
        self.assertTrue(hit["in_stock"])
        self.assertEqual(hit["price"], 1.65)
        self.assertEqual(
            hit["product_url"],
            "https://getsomegame.tcgplayerpro.com/catalog/magic/commander-bloomburrow/sol-ring/559736",
        )
        self.assertEqual(mock_session.post.call_count, 0)

        # Direct lookup on an OOS productId returns in_stock=False cleanly
        sku_oos_resp = MagicMock(status_code=200)
        sku_oos_resp.json.return_value = [{"productId": 1042, "skus": [], "total": 0}]
        mock_session.get.side_effect = [sku_oos_resp]
        oos = provider.search_card("Black Lotus", set_code="LEA", finish="nonfoil", is_any_version=False, tcgplayer_id=1042)
        self.assertFalse(oos["in_stock"])
        self.assertEqual(oos["price"], 0.0)

    def test_gsg_specific_set_and_collector_number_filtering(self):
        mock_session = MagicMock()
        search_resp = MagicMock(status_code=200)
        search_resp.json.return_value = {
            "products": {
                "totalItems": 2,
                "items": [
                    {
                        "id": 285795,
                        "name": "Sol Ring (249)",
                        "lowestPrice": 2.09,
                        "setName": "Universes Beyond: Warhammer 40,000",
                        "setUrlName": "universes-beyond-warhammer-40000",
                        "productLineUrlName": "magic",
                        "productUrlName": "sol-ring-249",
                    },
                    {
                        "id": 285815,
                        "name": "Sol Ring (251)",
                        "lowestPrice": 2.61,
                        "setName": "Universes Beyond: Warhammer 40,000",
                        "setUrlName": "universes-beyond-warhammer-40000",
                        "productLineUrlName": "magic",
                        "productUrlName": "sol-ring-251",
                    },
                ],
            }
        }
        skus_resp = MagicMock(status_code=200)
        skus_resp.json.return_value = [
            {
                "productId": 285815,
                "skus": [
                    {
                        "conditionName": "Lightly Played",
                        "languageName": "English",
                        "price": 2.61,
                        "quantity": 1,
                        "isFoil": False,
                    }
                ],
            }
        ]
        mock_session.post.return_value = search_resp
        mock_session.get.return_value = skus_resp

        provider = GetSomeGameProvider(session=mock_session, cache_ttl_seconds=600, use_shared_cache=False)
        hit = provider.search_card(
            "Sol Ring",
            set_name="Warhammer 40,000 Commander",
            set_code="40K",
            collector_number="251",
            finish="nonfoil",
            is_any_version=False,
        )
        self.assertTrue(hit["in_stock"])
        self.assertEqual(hit["price"], 2.61)
        self.assertIn("sol-ring-251", hit["product_url"])

        # Requesting a set not in stock must return in_stock=False rather than wrong set
        miss = provider.search_card(
            "Sol Ring",
            set_name="Alpha Edition",
            set_code="LEA",
            collector_number="270",
            finish="nonfoil",
            is_any_version=False,
        )
        self.assertFalse(miss["in_stock"])

    def test_gsg_sealed_find_offer_by_product_id(self):
        mock_session = MagicMock()
        sku_resp = MagicMock(status_code=200)
        sku_resp.json.return_value = [
            {
                "productId": 675621,
                "skus": [
                    {
                        "conditionName": "Unopened",
                        "languageName": "English",
                        "price": 54.95,
                        "quantity": 2,
                        "isFoil": False,
                    }
                ],
            }
        ]
        det_resp = MagicMock(status_code=200)
        det_resp.json.return_value = {
            "id": 675621,
            "name": "Marvel Super Heroes Scene Box Case",
            "setUrlName": "marvel-super-heroes",
            "productLineUrlName": "magic",
            "productUrlName": "marvel-super-heroes-scene-box-case",
        }
        mock_session.get.side_effect = [sku_resp, det_resp]

        provider = GetSomeGameProvider(session=mock_session, cache_ttl_seconds=600, use_shared_cache=False)
        offer = provider.find_offer("Marvel Super Heroes Scene Box Case", tcgplayer_product_id=675621)
        self.assertIsNotNone(offer)
        self.assertEqual(offer["vendor_name"], "Get Some Game")
        self.assertEqual(offer["price"], 54.95)
        self.assertEqual(offer["condition"], "Unopened")
        self.assertTrue(offer["in_stock"])
        self.assertIn("/675621", offer["product_url"])


class GetSomeGameIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "DISCORD_WEBHOOK_URL": "",
            "ADMIN_EMAIL": "admin@chimera.local",
        })
        cls.client = cls.app.test_client()
        with cls.app.app_context():
            db.create_all()

    def setUp(self):
        with self.app.app_context():
            db.session.query(VendorPrice).delete()
            db.session.query(WatchlistItem).delete()
            db.session.query(SystemSetting).delete()
            db.session.query(User).delete()
            db.session.query(AllowedEmail).delete()
            db.session.commit()

    def _login(self):
        with self.app.app_context():
            db.session.add(AllowedEmail(email="tester@chimera.local", is_admin=False, added_by="test"))
            u = User(email="tester@chimera.local", name="Tester", is_active=True)
            db.session.add(u)
            db.session.commit()
            uid = u.id
        with self.client.session_transaction() as sess:
            sess["user_id"] = uid
            sess["user_email"] = "tester@chimera.local"
            sess["is_admin"] = False
        return uid

    def test_poll_card_upserts_gsg_and_dispatches_restock_alert(self):
        uid = self._login()
        with self.app.app_context():
            item = WatchlistItem(
                user_id=uid,
                name="Sol Ring",
                scryfall_id="abc-123",
                finish="nonfoil",
                target_price=1.00,
                notify_mm_stock=False,
                notify_ck_stock=False,
                notify_scg_stock=False,
                notify_csi_stock=False,
                notify_gsg_stock=True,
            )
            db.session.add(item)
            db.session.commit()
            item_id = item.id

            engine = DealEngine(app=self.app)
            with patch.object(engine.scryfall, "get_tcgplayer_price", return_value={"vendor_name": "TCGplayer", "price": 2.00, "condition": "NM", "in_stock": True, "product_url": "https://tcg.test"}), \
                 patch.object(engine.mightymeeple, "search_card", return_value=None), \
                 patch.object(engine.ebay, "search_card", return_value=None), \
                 patch.object(engine.cardkingdom_singles, "search_card", return_value=None), \
                 patch.object(engine.starcitygames, "search_card", return_value=None), \
                 patch.object(engine.coolstuffinc, "search_card", return_value=None), \
                 patch.object(engine.getsomegame, "search_card", return_value={"vendor_name": "Get Some Game", "price": 1.65, "condition": "NM", "in_stock": True, "product_url": "https://getsomegame.tcgplayerpro.com/catalog/magic/commander-bloomburrow/sol-ring/559736"}), \
                 patch.object(engine, "send_discord_gsg_stock_alert") as mock_gsg_alert:
                res = engine.poll_card(item, notify=True, fast_mode=False)

            self.assertTrue(res["gsg_in_stock"])
            self.assertEqual(mock_gsg_alert.call_count, 1)

            refreshed = db.session.get(WatchlistItem, item_id)
            self.assertEqual(refreshed.get_some_game_price, 1.65)
            self.assertTrue(refreshed.gsg_in_stock)

    def test_toggle_route_cadence_and_ui_rendering(self):
        uid = self._login()
        with self.app.app_context():
            card = WatchlistItem(user_id=uid, name="Command Tower", finish="nonfoil", target_price=0.50)
            sealed = WatchlistItem(
                user_id=uid,
                name="Marvel Super Heroes Scene Box Case",
                finish="sealed",
                tcgplayer_product_id=675621,
                target_price=60.0,
            )
            db.session.add_all([card, sealed])
            db.session.flush()
            db.session.add(
                VendorPrice(
                    watchlist_id=sealed.id,
                    vendor_name="Get Some Game",
                    price=54.95,
                    condition="Unopened",
                    in_stock=True,
                    product_url="https://getsomegame.tcgplayerpro.com/catalog/magic/marvel-super-heroes/marvel-super-heroes-scene-box-case/675621",
                )
            )
            db.session.commit()
            cid = card.id

        r_gsg = self.client.post(f"/api/watchlist/toggle-gsg-alert/{cid}")
        self.assertEqual(r_gsg.status_code, 200)
        self.assertFalse(r_gsg.get_json()["notify_gsg_stock"])

        r_cad = self.client.post(
            "/api/settings/cadence",
            data=json.dumps({"notify_gsg_stock_enabled": False}),
            content_type="application/json",
        )
        self.assertEqual(r_cad.status_code, 200)
        self.assertFalse(r_cad.get_json()["notify_gsg_stock_enabled"])

        r_deals = self.client.get("/deals")
        self.assertEqual(r_deals.status_code, 200)
        html = r_deals.data.decode("utf-8")
        self.assertIn("Get Some Game", html)
        self.assertIn("$54.95", html)
        self.assertIn("buyout-enable-gsg", html)

        r_idx = self.client.get("/")
        self.assertEqual(r_idx.status_code, 200)
        idx_html = r_idx.data.decode("utf-8")
        self.assertIn("gsg_in_stock", idx_html)
        self.assertIn(f"gsg-alert-btn-{cid}", idx_html)
        self.assertIn("Get Some Game", idx_html)


if __name__ == "__main__":
    unittest.main()
