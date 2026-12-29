"""
Unit & Integration Tests for Twist of Fate Games Provider (Shopify storefront),
DealEngine polling/alerts, Flask toggle/cadence/UI routes, and Tag Buyout Optimizer.
"""

import json
import unittest
from unittest.mock import MagicMock, patch

from app import create_app
from deal_engine import DealEngine
from models import AllowedEmail, SystemSetting, User, VendorPrice, WatchlistItem, db
from providers.twistoffategames import (
    TwistOfFateGamesProvider,
    _parse_card_details_from_body,
)
from tag_buyout_optimizer import DEDICATED_STORES, DEFAULT_STORE_SHIPPING, TagBuyoutOptimizer


def _make_suggest_resp(products):
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"resources": {"results": {"products": products}}}
    return resp


class TwistOfFateGamesProviderUnitTests(unittest.TestCase):
    def setUp(self):
        TwistOfFateGamesProvider.clear_shared_cache()

    def test_parse_both_body_html_formats(self):
        ul_body = (
            "<h3>Printing and card details</h3>"
            "<ul>"
            "<li><strong>Set:</strong> Aetherdrift</li>"
            "<li><strong>Collector number:</strong> 136</li>"
            "<li><strong>Finish:</strong> Nonfoil</li>"
            "<li><strong>Condition:</strong> Near Mint</li>"
            "<li><strong>Language:</strong> English</li>"
            "</ul>"
        )
        dl_body = (
            "<h3>Printing and card details</h3>"
            "<dl>"
            "<dt>Set</dt><dd>Secret Lair Countdown Kit</dd>"
            "<dt>Collector number</dt><dd>83</dd>"
            "<dt>Finish</dt><dd>Etched Foil</dd>"
            "<dt>Condition</dt><dd>Lightly Played</dd>"
            "<dt>Language</dt><dd>English</dd>"
            "</dl>"
        )

        d1 = _parse_card_details_from_body(ul_body)
        self.assertEqual(d1["set"], "Aetherdrift")
        self.assertEqual(d1["collector number"], "136")
        self.assertEqual(d1["finish"], "Nonfoil")
        self.assertEqual(d1["condition"], "Near Mint")
        self.assertEqual(d1["language"], "English")

        d2 = _parse_card_details_from_body(dl_body)
        self.assertEqual(d2["set"], "Secret Lair Countdown Kit")
        self.assertEqual(d2["collector number"], "83")
        self.assertEqual(d2["finish"], "Etched Foil")
        self.assertEqual(d2["condition"], "Lightly Played")
        self.assertEqual(d2["language"], "English")

    def test_any_version_finish_condition_filtering_and_caching(self):
        mock_session = MagicMock()
        products = [
            # Secret Lair sealed drop must be ignored
            {
                "id": 1,
                "title": "Secret Lair x Deadpool - Sol Ring",
                "handle": "secret-lair-deadpool",
                "type": "Secret Lair Sealed Drop",
                "available": True,
                "price": "1.00",
                "url": "/products/secret-lair-deadpool?_pos=1",
                "body": "<p>One sealed Secret Lair drop.</p>",
            },
            # Japanese printing must be skipped for English requests
            {
                "id": 2,
                "title": "Sol Ring (JP Alternate Art)",
                "handle": "sol-ring-jp",
                "type": "Magic: The Gathering",
                "available": True,
                "price": "0.99",
                "url": "/products/sol-ring-jp?_pos=2",
                "body": (
                    "<dl><dt>Set</dt><dd>Strixhaven</dd><dt>Collector number</dt><dd>1</dd>"
                    "<dt>Finish</dt><dd>Nonfoil</dd><dt>Condition</dt><dd>Near Mint</dd>"
                    "<dt>Language</dt><dd>Japanese</dd></dl>"
                ),
            },
            # English LP nonfoil (cheaper than NM, should win nonfoil any-version)
            {
                "id": 3,
                "title": "Sol Ring",
                "handle": "sol-ring-lp",
                "type": "Magic: The Gathering",
                "available": True,
                "price": "1.45",
                "url": "/products/sol-ring-lp?_pos=3",
                "body": (
                    "<ul><li><strong>Set:</strong> Commander Masters</li>"
                    "<li><strong>Collector number:</strong> 410</li>"
                    "<li><strong>Finish:</strong> Nonfoil</li>"
                    "<li><strong>Condition:</strong> Lightly Played</li></ul>"
                ),
            },
            # English NM nonfoil (more expensive)
            {
                "id": 4,
                "title": "Sol Ring",
                "handle": "sol-ring-nm",
                "type": "Magic: The Gathering",
                "available": True,
                "price": "1.80",
                "url": "/products/sol-ring-nm?_pos=4",
                "body": (
                    "<dl><dt>Set</dt><dd>Commander: Bloomburrow</dd>"
                    "<dt>Collector number</dt><dd>250</dd>"
                    "<dt>Finish</dt><dd>Nonfoil</dd>"
                    "<dt>Condition</dt><dd>Near Mint</dd></dl>"
                ),
            },
            # English NM foil
            {
                "id": 5,
                "title": "Sol Ring",
                "handle": "sol-ring-foil",
                "type": "Magic: The Gathering",
                "available": True,
                "price": "4.25",
                "url": "/products/sol-ring-foil?_pos=5",
                "body": (
                    "<dl><dt>Set</dt><dd>Commander Legends</dd>"
                    "<dt>Collector number</dt><dd>332</dd>"
                    "<dt>Finish</dt><dd>Foil</dd>"
                    "<dt>Condition</dt><dd>Near Mint</dd></dl>"
                ),
            },
            # English NM etched foil
            {
                "id": 6,
                "title": "Sol Ring (Foil Etched)",
                "handle": "sol-ring-etched",
                "type": "Magic: The Gathering",
                "available": True,
                "price": "6.50",
                "url": "/products/sol-ring-etched?_pos=6",
                "body": (
                    "<dl><dt>Set</dt><dd>Commander Legends</dd>"
                    "<dt>Collector number</dt><dd>555</dd>"
                    "<dt>Finish</dt><dd>Etched Foil</dd>"
                    "<dt>Condition</dt><dd>Near Mint</dd></dl>"
                ),
            },
        ]
        mock_session.get.return_value = _make_suggest_resp(products)

        provider = TwistOfFateGamesProvider(session=mock_session, cache_ttl_seconds=600, use_shared_cache=False)

        nf = provider.search_card("Sol Ring", finish="nonfoil", is_any_version=True)
        self.assertTrue(nf["in_stock"])
        self.assertEqual(nf["vendor_name"], "Twist of Fate Games")
        self.assertEqual(nf["price"], 1.45)
        self.assertEqual(nf["condition"], "LP")
        self.assertEqual(nf["product_url"], "https://www.twistoffategames.com/products/sol-ring-lp")
        self.assertEqual(mock_session.get.call_count, 1)

        # Foil uses cached suggest result (1 call since len(products) < 10 and foil already present)
        foil = provider.search_card("Sol Ring", finish="foil", is_any_version=True)
        self.assertTrue(foil["in_stock"])
        self.assertEqual(foil["price"], 4.25)
        self.assertEqual(foil["condition"], "NM")
        self.assertEqual(mock_session.get.call_count, 1)

        # Etched uses cached suggest result
        etched = provider.search_card("Sol Ring", finish="etched", is_any_version=True)
        self.assertTrue(etched["in_stock"])
        self.assertEqual(etched["price"], 6.50)
        self.assertEqual(etched["condition"], "NM")
        self.assertEqual(mock_session.get.call_count, 1)

        # Any finish picks lowest overall ($1.45 LP)
        any_fin = provider.search_card("Sol Ring", finish="any", is_any_version=True)
        self.assertTrue(any_fin["in_stock"])
        self.assertEqual(any_fin["price"], 1.45)

    def test_specific_set_cn_equivalence_and_fallback_body_query(self):
        mock_session = MagicMock()

        # First title-only query returns 10 unrelated/other-set items; fallback title,body query finds target
        q1_resp = _make_suggest_resp([
            {
                "id": 100 + i,
                "title": "Sol Ring",
                "handle": f"sol-ring-{i}",
                "type": "Magic: The Gathering",
                "available": True,
                "price": "2.00",
                "body": f"<dl><dt>Set</dt><dd>Other Set {i}</dd><dt>Collector number</dt><dd>{i}</dd><dt>Finish</dt><dd>Nonfoil</dd><dt>Condition</dt><dd>Near Mint</dd></dl>",
            }
            for i in range(10)
        ])
        q2_resp = _make_suggest_resp([
            {
                "id": 999,
                "title": "Sol Ring",
                "handle": "sol-ring-blc-250",
                "type": "Magic: The Gathering",
                "available": True,
                "price": "1.75",
                "body": "<dl><dt>Set</dt><dd>Commander: Bloomburrow</dd><dt>Collector number</dt><dd>250</dd><dt>Finish</dt><dd>Nonfoil</dd><dt>Condition</dt><dd>Near Mint</dd></dl>",
            }
        ])
        mock_session.get.side_effect = [q1_resp, q2_resp]

        provider = TwistOfFateGamesProvider(session=mock_session, cache_ttl_seconds=600, use_shared_cache=False)
        hit = provider.search_card(
            "Sol Ring",
            set_name="Bloomburrow Commander",
            set_code="BLC",
            collector_number="0250",
            finish="nonfoil",
            is_any_version=False,
        )
        self.assertTrue(hit["in_stock"])
        self.assertEqual(hit["price"], 1.75)
        self.assertEqual(hit["product_url"], "https://www.twistoffategames.com/products/sol-ring-blc-250")
        self.assertEqual(mock_session.get.call_count, 2)

        # Requesting a set not in stock returns in_stock=False
        mock_session.get.side_effect = [_make_suggest_resp([])]
        miss = provider.search_card(
            "Sol Ring",
            set_name="Limited Edition Alpha",
            set_code="LEA",
            collector_number="270",
            finish="nonfoil",
            is_any_version=False,
        )
        self.assertFalse(miss["in_stock"])
        self.assertEqual(miss["price"], 0.0)

    def test_dfc_and_multi_parenthetical_title_matching(self):
        mock_session = MagicMock()
        mock_session.get.return_value = _make_suggest_resp([
            {
                "id": 77,
                "title": "My Precious (Showcase) (Surge Foil)",
                "handle": "my-precious-showcase-surge-foil",
                "type": "Magic: The Gathering",
                "available": True,
                "price": "13.56",
                "body": "<dl><dt>Set</dt><dd>The Hobbit</dd><dt>Collector number</dt><dd>271</dd><dt>Finish</dt><dd>Surge Foil</dd><dt>Condition</dt><dd>Near Mint</dd></dl>",
            },
            {
                "id": 78,
                "title": "Bala Ged Recovery // Bala Ged Sanctuary",
                "handle": "bala-ged-recovery",
                "type": "Magic: The Gathering",
                "available": True,
                "price": "4.50",
                "body": "<dl><dt>Set</dt><dd>Zendikar Rising</dd><dt>Collector number</dt><dd>180</dd><dt>Finish</dt><dd>Nonfoil</dd><dt>Condition</dt><dd>Near Mint</dd></dl>",
            },
        ])

        provider = TwistOfFateGamesProvider(session=mock_session, cache_ttl_seconds=600, use_shared_cache=False)

        surge = provider.search_card("My Precious", finish="foil", is_any_version=True)
        self.assertTrue(surge["in_stock"])
        self.assertEqual(surge["price"], 13.56)

        dfc = provider.search_card("Bala Ged Recovery // Bala Ged Sanctuary", finish="nonfoil", is_any_version=True)
        self.assertTrue(dfc["in_stock"])
        self.assertEqual(dfc["price"], 4.50)


class TwistOfFateGamesIntegrationTests(unittest.TestCase):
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

    def test_poll_card_upserts_tof_and_dispatches_restock_alert(self):
        uid = self._login()
        with self.app.app_context():
            item = WatchlistItem(
                user_id=uid,
                name="Lightning Bolt",
                scryfall_id="bolt-123",
                finish="nonfoil",
                target_price=1.00,
                notify_mm_stock=False,
                notify_ck_stock=False,
                notify_scg_stock=False,
                notify_csi_stock=False,
                notify_gsg_stock=False,
                notify_tof_stock=True,
            )
            db.session.add(item)
            db.session.commit()
            item_id = item.id

            engine = DealEngine(app=self.app)
            with patch.object(engine.scryfall, "get_tcgplayer_price", return_value={"vendor_name": "TCGplayer", "price": 3.00, "condition": "NM", "in_stock": True, "product_url": "https://tcg.test"}), \
                 patch.object(engine.mightymeeple, "search_card", return_value=None), \
                 patch.object(engine.ebay, "search_card", return_value=None), \
                 patch.object(engine.cardkingdom_singles, "search_card", return_value=None), \
                 patch.object(engine.starcitygames, "search_card", return_value=None), \
                 patch.object(engine.coolstuffinc, "search_card", return_value=None), \
                 patch.object(engine.getsomegame, "search_card", return_value=None), \
                 patch.object(engine.twistoffategames, "search_card", return_value={"vendor_name": "Twist of Fate Games", "price": 2.80, "condition": "NM", "in_stock": True, "product_url": "https://www.twistoffategames.com/products/lightning-bolt"}), \
                 patch.object(engine, "send_discord_tof_stock_alert") as mock_tof_alert:
                res = engine.poll_card(item, notify=True, fast_mode=False)

            self.assertTrue(res["tof_in_stock"])
            self.assertEqual(mock_tof_alert.call_count, 1)

            refreshed = db.session.get(WatchlistItem, item_id)
            self.assertEqual(refreshed.twist_of_fate_games_price, 2.80)
            self.assertTrue(refreshed.tof_in_stock)

    def test_toggle_route_cadence_and_ui_rendering(self):
        uid = self._login()
        with self.app.app_context():
            card = WatchlistItem(user_id=uid, name="Command Tower", finish="nonfoil", target_price=0.50)
            db.session.add(card)
            db.session.flush()
            db.session.add(
                VendorPrice(
                    watchlist_id=card.id,
                    vendor_name="Twist of Fate Games",
                    price=0.35,
                    condition="NM",
                    in_stock=True,
                    product_url="https://www.twistoffategames.com/products/command-tower",
                )
            )
            db.session.commit()
            cid = card.id

        r_tof = self.client.post(f"/api/watchlist/toggle-tof-alert/{cid}")
        self.assertEqual(r_tof.status_code, 200)
        self.assertFalse(r_tof.get_json()["notify_tof_stock"])

        r_cad = self.client.post(
            "/api/settings/cadence",
            data=json.dumps({"notify_tof_stock_enabled": False}),
            content_type="application/json",
        )
        self.assertEqual(r_cad.status_code, 200)
        self.assertFalse(r_cad.get_json()["notify_tof_stock_enabled"])

        r_deals = self.client.get("/deals")
        self.assertEqual(r_deals.status_code, 200)
        deals_html = r_deals.data.decode("utf-8")
        self.assertIn("Twist of Fate Games", deals_html)
        self.assertIn("buyout-enable-tof", deals_html)

        r_idx = self.client.get("/")
        self.assertEqual(r_idx.status_code, 200)
        idx_html = r_idx.data.decode("utf-8")
        self.assertIn("tof_in_stock", idx_html)
        self.assertIn(f"tof-alert-btn-{cid}", idx_html)
        self.assertIn("Twist of Fate Games", idx_html)

    def test_tag_buyout_optimizer_includes_twist_of_fate_games(self):
        self.assertIn("Twist of Fate Games", DEDICATED_STORES)
        self.assertIn("Twist of Fate Games", DEFAULT_STORE_SHIPPING)
        self.assertEqual(DEFAULT_STORE_SHIPPING["Twist of Fate Games"]["free_threshold"], 200.00)

        item = MagicMock(spec=WatchlistItem)
        item.id = 1
        item.name = "Lightning Bolt"
        item.tag = "Burn"
        item.finish = "nonfoil"
        item.set_code = None
        item.collector_number = None
        item.scryfall_id = None
        item.is_any_version = True
        item.is_sealed = False
        item.tcgplayer_market_price = 2.0
        item.market_price = 2.0
        item.vendor_prices = []

        mock_de = MagicMock()
        mock_de.cardkingdom_singles.search_card.return_value = None
        mock_de.starcitygames.search_card.return_value = None
        mock_de.coolstuffinc.search_card.return_value = None
        mock_de.mightymeeple.search_card.return_value = None
        mock_de.getsomegame.search_card.return_value = None
        mock_de.twistoffategames.search_card.return_value = {
            "vendor_name": "Twist of Fate Games",
            "price": 1.25,
            "condition": "NM",
            "in_stock": True,
            "product_url": "https://www.twistoffategames.com/products/lightning-bolt",
        }

        opt = TagBuyoutOptimizer(deal_engine=mock_de)
        with patch.object(opt, "_gather_tcgplayer_offers", return_value=([], {"sellers_discovered": 0, "sellers_deep_checked": 0})):
            res = opt.optimize(
                [item],
                "Burn",
                live_refresh_dedicated=True,
                dedicated_stores={"Twist of Fate Games": {"enabled": True, "shipping": 4.99, "free_threshold": 200.0}},
            )

        self.assertTrue(mock_de.twistoffategames.search_card.called)
        self.assertEqual(res["recommended_plan"]["subtotal"], 1.25)


if __name__ == "__main__":
    unittest.main()
