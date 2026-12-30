import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import requests

from app import create_app
from deal_engine import DealEngine
from models import AllowedEmail, User, VendorPrice, WatchlistItem, db
from providers.manapool import ManaPoolProvider
from tag_buyout_optimizer import DEDICATED_STORES, DEFAULT_STORE_SHIPPING, TagBuyoutOptimizer


def _make_mock_response(payload, status_code=200, headers=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.json.return_value = payload
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}")
    return resp


SAMPLE_SINGLES_PAYLOAD = {
    "meta": {"as_of": "2026-12-30T04:30:39.299Z", "base_url": "https://manapool.com"},
    "data": [
        {
            "name": "Sol Ring",
            "set_code": "CMM",
            "number": "410",
            "scryfall_id": "sf-sol-cmm",
            "scryfall_ids": ["sf-sol-cmm", "sf-sol-cmm-alt"],
            "tcgplayer_product_id": 500001,
            "available_quantity": 12,
            "is_oversized": False,
            "promo_types": [],
            "price_cents": 150,
            "price_cents_lp_plus": 175,
            "price_cents_nm": 195,
            "price_cents_foil": 400,
            "price_cents_lp_plus_foil": None,
            "price_cents_nm_foil": 450,
            "price_cents_etched": None,
            "price_cents_lp_plus_etched": None,
            "price_cents_nm_etched": None,
            "price_market": 180,
            "price_market_foil": 420,
            "url": "https://manapool.com/card/cmm/410/sol-ring",
        },
        {
            "name": "Sol Ring",
            "set_code": "30A",
            "number": "272",
            "scryfall_id": "sf-sol-30a",
            "scryfall_ids": ["sf-sol-30a"],
            "tcgplayer_product_id": 500002,
            "available_quantity": 3,
            "is_oversized": False,
            "promo_types": [],
            "price_cents": 50,
            "price_cents_lp_plus": 50,
            "price_cents_nm": 50,
            "price_cents_foil": None,
            "price_cents_lp_plus_foil": None,
            "price_cents_nm_foil": None,
            "price_cents_etched": None,
            "price_cents_lp_plus_etched": None,
            "price_cents_nm_etched": None,
            "url": "https://manapool.com/card/30a/272/sol-ring",
        },
        {
            "name": "Sol Ring",
            "set_code": "OCMD",
            "number": "1",
            "scryfall_id": "sf-sol-oversized",
            "scryfall_ids": ["sf-sol-oversized"],
            "tcgplayer_product_id": 500003,
            "available_quantity": 5,
            "is_oversized": True,
            "promo_types": [],
            "price_cents_nm": 45,
            "url": "https://manapool.com/card/ocmd/1/sol-ring",
        },
        {
            "name": "Abaddon the Despoiler",
            "set_code": "40K",
            "number": "319",
            "scryfall_id": "sf-abaddon-thick",
            "scryfall_ids": ["sf-abaddon-thick"],
            "tcgplayer_product_id": None,
            "available_quantity": 10,
            "is_oversized": False,
            "promo_types": ["thick", "universesbeyond"],
            "price_cents_etched": 26,
            "price_cents_lp_plus_etched": 26,
            "price_cents_nm_etched": 26,
            "url": "https://manapool.com/card/40k/319/abaddon-the-despoiler",
        },
        {
            "name": "Abaddon the Despoiler",
            "set_code": "40K",
            "number": "2",
            "scryfall_id": "sf-abaddon-real",
            "scryfall_ids": ["sf-abaddon-real"],
            "tcgplayer_product_id": 600001,
            "available_quantity": 4,
            "is_oversized": False,
            "promo_types": ["universesbeyond"],
            "price_cents_foil": 120,
            "price_cents_lp_plus_foil": 135,
            "price_cents_nm_foil": None,
            "price_cents_etched": 210,
            "price_cents_lp_plus_etched": None,
            "price_cents_nm_etched": 250,
            "url": "https://manapool.com/card/40k/2/abaddon-the-despoiler",
        },
        {
            "name": "Delver of Secrets // Insectile Aberration",
            "set_code": "INR",
            "number": "60",
            "scryfall_id": "sf-delver-inr",
            "scryfall_ids": ["sf-delver-inr"],
            "tcgplayer_product_id": 700001,
            "available_quantity": 8,
            "is_oversized": False,
            "promo_types": [],
            "price_cents": 33,
            "price_cents_lp_plus": None,
            "price_cents_nm": None,
            "url": "https://manapool.com/card/inr/60/delver-of-secrets",
        },
        {
            "name": "Playtest Only Card",
            "set_code": "MB2",
            "number": "99",
            "scryfall_id": "sf-playtest",
            "scryfall_ids": ["sf-playtest"],
            "tcgplayer_product_id": 700099,
            "available_quantity": 2,
            "is_oversized": False,
            "promo_types": ["playtest"],
            "price_cents_nm": 999,
            "url": "https://manapool.com/card/mb2/99/playtest-only-card",
        },
    ],
}

SAMPLE_SEALED_PAYLOAD = {
    "meta": {"as_of": "2026-12-30T04:31:27.383Z"},
    "data": [
        {
            "product_type": "mtg_sealed",
            "product_id": "mp-blb-pbb",
            "set_code": "BLB",
            "name": "Bloomburrow Play Booster Box",
            "tcgplayer_product_id": 541235,
            "language_id": "EN",
            "low_price": 13999,
            "available_quantity": 15,
            "price_market": 14500,
            "url": "https://manapool.com/sealed/blb/play-booster-box",
        },
        {
            "product_type": "mtg_sealed",
            "product_id": "mp-blb-pbb-jp",
            "set_code": "BLB",
            "name": "Bloomburrow Play Booster Box",
            "tcgplayer_product_id": 541235,
            "language_id": "JP",
            "low_price": 10500,
            "available_quantity": 2,
            "price_market": 11000,
            "url": "https://manapool.com/sealed/blb/play-booster-box-jp",
        },
        {
            "product_type": "mtg_sealed",
            "product_id": "mp-dsk-bundle",
            "set_code": "DSK",
            "name": "Duskmourn: House of Horror Bundle",
            "tcgplayer_product_id": 555001,
            "language_id": "EN",
            "low_price": 4250,
            "available_quantity": 0,
            "price_market": 4500,
            "url": "https://manapool.com/sealed/dsk/bundle",
        },
    ],
}


class ManaPoolProviderUnitTests(unittest.TestCase):
    def setUp(self):
        ManaPoolProvider.clear_shared_cache()

    def tearDown(self):
        ManaPoolProvider.clear_shared_cache()

    def _make_provider(self, singles_payload=None, sealed_payload=None):
        sess = MagicMock(spec=requests.Session)
        sess.headers = {}

        def _get(url, **kwargs):
            if "singles" in url:
                return _make_mock_response(singles_payload or SAMPLE_SINGLES_PAYLOAD, headers={"ETag": '"mp-s-1"'})
            return _make_mock_response(sealed_payload or SAMPLE_SEALED_PAYLOAD, headers={"ETag": '"mp-seal-1"'})

        sess.get.side_effect = _get
        return ManaPoolProvider(session=sess, cache_ttl_seconds=1800, use_shared_cache=False), sess

    def test_singles_exact_scryfall_id_and_alt_array(self):
        provider, _ = self._make_provider()
        res = provider.search_card("Sol Ring", scryfall_id="sf-sol-cmm-alt", finish="nonfoil", is_any_version=False)
        self.assertIsNotNone(res)
        self.assertEqual(res["vendor_name"], "ManaPool")
        self.assertEqual(res["price"], 1.95)
        self.assertEqual(res["condition"], "NM")
        self.assertTrue(res["in_stock"])
        self.assertEqual(res["qty_retail"], 12)
        self.assertEqual(res["product_url"], "https://manapool.com/card/cmm/410/sol-ring")

    def test_singles_tcgplayer_pid_and_set_collector_matching(self):
        provider, _ = self._make_provider()
        by_pid = provider.search_card("Sol Ring", tcgplayer_product_id=500001, finish="foil", is_any_version=False)
        self.assertIsNotNone(by_pid)
        self.assertEqual(by_pid["price"], 4.50)
        self.assertEqual(by_pid["condition"], "NM")

        by_set_cn = provider.search_card("Sol Ring", set_code="cmm", collector_number="0410", finish="nonfoil", is_any_version=False)
        self.assertIsNotNone(by_set_cn)
        self.assertEqual(by_set_cn["price"], 1.95)

        missing = provider.search_card("Sol Ring", scryfall_id="nonexistent-id", set_code="LEA", collector_number="999", is_any_version=False)
        self.assertIsNone(missing)

    def test_any_version_excludes_non_playable_and_falls_back_if_only_non_playable(self):
        provider, _ = self._make_provider()
        sol = provider.search_card("Sol Ring", finish="nonfoil", is_any_version=True)
        self.assertIsNotNone(sol)
        self.assertEqual(sol["edition"], "CMM")
        self.assertEqual(sol["price"], 1.95)

        abaddon = provider.search_card("Abaddon the Despoiler", finish="etched", is_any_version=True)
        self.assertIsNotNone(abaddon)
        self.assertEqual(abaddon["price"], 2.50)

        playtest = provider.search_card("Playtest Only Card", finish="nonfoil", is_any_version=True)
        self.assertIsNotNone(playtest)
        self.assertEqual(playtest["price"], 9.99)

    def test_finish_and_condition_fallbacks_and_dfc_name(self):
        provider, _ = self._make_provider()
        foil_lp = provider.search_card("Abaddon the Despoiler", scryfall_id="sf-abaddon-real", finish="foil", is_any_version=False)
        self.assertIsNotNone(foil_lp)
        self.assertEqual(foil_lp["price"], 1.35)
        self.assertEqual(foil_lp["condition"], "LP")

        any_fin = provider.search_card("Abaddon the Despoiler", scryfall_id="sf-abaddon-real", finish="any", is_any_version=False)
        self.assertIsNotNone(any_fin)
        self.assertEqual(any_fin["price"], 1.35)

        dfc = provider.search_card("Delver of Secrets", finish="nonfoil", is_any_version=True)
        self.assertIsNotNone(dfc)
        self.assertEqual(dfc["price"], 0.33)
        self.assertEqual(dfc["condition"], "MP")

    def test_etag_304_cache_reuse(self):
        sess = MagicMock(spec=requests.Session)
        sess.headers = {}
        sess.get.side_effect = [
            _make_mock_response(SAMPLE_SINGLES_PAYLOAD, status_code=200, headers={"ETag": '"etag-1"'}),
            _make_mock_response({}, status_code=304, headers={"ETag": '"etag-1"'}),
        ]
        provider = ManaPoolProvider(session=sess, cache_ttl_seconds=0, use_shared_cache=False)
        first = provider.search_card("Sol Ring", is_any_version=True)
        second = provider.search_card("Sol Ring", is_any_version=True)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(first["price"], second["price"])
        self.assertEqual(sess.get.call_count, 2)
        self.assertEqual(sess.get.call_args_list[1].kwargs["headers"].get("If-None-Match"), '"etag-1"')

    def test_sealed_pid_and_title_matching(self):
        provider, _ = self._make_provider()
        by_pid = provider.find_offer("Bloomburrow Play Booster Box", tcgplayer_product_id=541235)
        self.assertIsNotNone(by_pid)
        self.assertEqual(by_pid["vendor_name"], "ManaPool")
        self.assertEqual(by_pid["price"], 139.99)
        self.assertEqual(by_pid["condition"], "Unopened")
        self.assertTrue(by_pid["in_stock"])

        by_title = provider.find_offer("Bloomburrow Play Booster Box")
        self.assertIsNotNone(by_title)
        self.assertEqual(by_title["price"], 139.99)

        oos = provider.find_offer("Duskmourn: House of Horror Bundle")
        self.assertIsNotNone(oos)
        self.assertEqual(oos["price"], 42.50)
        self.assertFalse(oos["in_stock"])


class ManaPoolAppAndEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_mp.db")
        self.app = create_app(
            {
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
                "SECRET_KEY": "test-mp-secret",
            }
        )
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            if not AllowedEmail.query.filter_by(email="tester@example.com").first():
                db.session.add(AllowedEmail(email="tester@example.com"))
            user = User(email="tester@example.com", name="Tester", is_admin=True)
            db.session.add(user)
            db.session.commit()
            self.user_id = user.id

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.tmp_dir.cleanup()

    def _login(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user_id
        return self.user_id

    def test_deal_engine_polls_manapool_singles_and_sealed_and_alerts(self):
        with self.app.app_context():
            item = WatchlistItem(
                user_id=self.user_id,
                name="Sol Ring",
                finish="nonfoil",
                target_price=2.50,
                notify_mp_stock=True,
            )
            sealed = WatchlistItem(
                user_id=self.user_id,
                name="Bloomburrow Play Booster Box",
                finish="sealed",
                tcgplayer_product_id=541235,
                target_price=145.00,
                notify_mp_stock=False,
            )
            db.session.add_all([item, sealed])
            db.session.commit()
            item_id = item.id
            sealed_id = sealed.id

            engine = DealEngine()
            with patch.object(engine.scryfall, "get_cheapest_tcgplayer_price", return_value={"price": 2.25, "market_price": 2.25, "product_url": "https://tcgplayer.com/sol"}), \
                 patch.object(engine.mightymeeple, "search_card", return_value=None), \
                 patch.object(engine.ebay, "search_card", return_value=None), \
                 patch.object(engine.cardkingdom_singles, "search_card", return_value=None), \
                 patch.object(engine.starcitygames, "search_card", return_value=None), \
                 patch.object(engine.coolstuffinc, "search_card", return_value=None), \
                 patch.object(engine.getsomegame, "search_card", return_value=None), \
                 patch.object(engine.twistoffategames, "search_card", return_value=None), \
                 patch.object(engine.manapool, "search_card", return_value={"vendor_name": "ManaPool", "price": 1.95, "condition": "NM", "in_stock": True, "product_url": "https://manapool.com/card/cmm/410/sol-ring"}), \
                 patch.object(engine, "send_discord_mp_stock_alert") as mock_mp_alert:
                res = engine.poll_card(item, notify=True, fast_mode=False)

            self.assertTrue(res["mp_in_stock"])
            self.assertEqual(mock_mp_alert.call_count, 1)
            refreshed = db.session.get(WatchlistItem, item_id)
            self.assertEqual(refreshed.manapool_price, 1.95)
            self.assertTrue(refreshed.mp_in_stock)

            with patch.object(engine.tcgplayer_sealed, "poll_sealed_product", return_value={"price": 150.00, "market_price": 150.00, "in_stock": True, "product_url": "https://tcgplayer.com/blb"}), \
                 patch.object(engine.cardkingdom_sealed, "find_offer", return_value=None), \
                 patch.object(engine.starcitygames, "find_offer", return_value=None), \
                 patch.object(engine.coolstuffinc, "find_offer", return_value=None), \
                 patch.object(engine.getsomegame, "find_offer", return_value=None), \
                 patch.object(engine.manapool, "find_offer", return_value={"vendor_name": "ManaPool", "price": 139.99, "condition": "Unopened", "in_stock": True, "product_url": "https://manapool.com/sealed/blb/play-booster-box"}), \
                 patch.object(engine.shopify_catalog, "find_offers", return_value={"best_trusted": None, "best_unverified": None}):
                engine.poll_sealed_item(sealed, notify=False, fast_mode=False)

            refreshed_sealed = db.session.get(WatchlistItem, sealed_id)
            self.assertEqual(refreshed_sealed.manapool_price, 139.99)
            self.assertTrue(refreshed_sealed.mp_in_stock)

    def test_toggle_route_cadence_and_ui_rendering(self):
        uid = self._login()
        with self.app.app_context():
            card = WatchlistItem(user_id=uid, name="Command Tower", finish="nonfoil", target_price=0.50)
            db.session.add(card)
            db.session.flush()
            db.session.add(
                VendorPrice(
                    watchlist_id=card.id,
                    vendor_name="ManaPool",
                    price=0.35,
                    condition="NM",
                    in_stock=True,
                    product_url="https://manapool.com/card/cmm/1/command-tower",
                )
            )
            db.session.commit()
            cid = card.id

        r_mp = self.client.post(f"/api/watchlist/toggle-mp-alert/{cid}")
        self.assertEqual(r_mp.status_code, 200)
        self.assertFalse(r_mp.get_json()["notify_mp_stock"])

        r_cad = self.client.post(
            "/api/settings/cadence",
            data=json.dumps({"notify_mp_stock_enabled": False}),
            content_type="application/json",
        )
        self.assertEqual(r_cad.status_code, 200)
        self.assertFalse(r_cad.get_json()["notify_mp_stock_enabled"])

        r_deals = self.client.get("/deals")
        self.assertEqual(r_deals.status_code, 200)
        deals_html = r_deals.data.decode("utf-8")
        self.assertIn("ManaPool", deals_html)
        self.assertIn("buyout-enable-mp", deals_html)

        r_idx = self.client.get("/")
        self.assertEqual(r_idx.status_code, 200)
        idx_html = r_idx.data.decode("utf-8")
        self.assertIn("mp_in_stock", idx_html)
        self.assertIn(f"mp-alert-btn-{cid}", idx_html)
        self.assertIn("ManaPool", idx_html)

    def test_tag_buyout_optimizer_includes_manapool(self):
        self.assertIn("ManaPool", DEDICATED_STORES)
        self.assertIn("ManaPool", DEFAULT_STORE_SHIPPING)
        self.assertEqual(DEFAULT_STORE_SHIPPING["ManaPool"]["free_threshold"], 60.00)
        self.assertEqual(DEFAULT_STORE_SHIPPING["ManaPool"]["mass_entry_url"], "https://manapool.com/add-deck")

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
        mock_de.twistoffategames.search_card.return_value = None
        mock_de.manapool.search_card.return_value = {
            "vendor_name": "ManaPool",
            "price": 1.15,
            "condition": "NM",
            "in_stock": True,
            "product_url": "https://manapool.com/card/clb/187/lightning-bolt",
        }

        opt = TagBuyoutOptimizer(deal_engine=mock_de)
        with patch.object(opt, "_gather_tcgplayer_offers", return_value=([], {"sellers_discovered": 0, "sellers_deep_checked": 0})):
            res = opt.optimize(
                [item],
                "Burn",
                live_refresh_dedicated=True,
                dedicated_stores={"ManaPool": {"enabled": True, "shipping": 4.99, "free_threshold": 60.0}},
            )

        self.assertTrue(mock_de.manapool.search_card.called)
        self.assertEqual(res["recommended_plan"]["subtotal"], 1.15)


if __name__ == "__main__":
    unittest.main()
