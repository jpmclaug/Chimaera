import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from app import create_app
from chimera_mcp import execute_mcp_tool
from deal_engine import DealEngine
from models import AllowedEmail, User, VendorPrice, WatchlistItem, db
from providers.shopify_catalog import ShopifyCatalogProvider
from providers.singles_matcher import (
    build_single_search_query,
    extract_single_condition,
    extract_single_finish,
    is_non_us_shopify_store,
    match_single_offer,
)


def _catalog_resp(products):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "structuredContent": {
                "pagination": {"has_next_page": False},
                "products": products,
            }
        },
    }


def _product(pid, title, handle, price_cents, shop_gid, shop_name, shop_domain, url):
    return {
        "id": f"gid://shopify/p/{pid}",
        "title": title,
        "handle": handle,
        "variants": [
            {
                "id": f"gid://shopify/ProductVariant/{pid}",
                "title": title,
                "handle": handle,
                "url": url,
                "checkout_url": url,
                "price": {"amount": price_cents, "currency": "USD"},
                "availability": {"available": True},
                "seller": {
                    "id": shop_gid,
                    "name": shop_name,
                    "domain": shop_domain,
                    "url": f"https://{shop_domain}",
                },
            }
        ],
    }


class SinglesMatcherUnitTests(unittest.TestCase):
    def test_is_non_us_shopify_store(self):
        self.assertTrue(is_non_us_shopify_store(shop_domain="store.401games.ca", shop_name="401 Games"))
        self.assertTrue(is_non_us_shopify_store(shop_domain="facetofacegames.com", shop_name="Face to Face Games"))
        self.assertTrue(is_non_us_shopify_store(shop_domain="gameology.com.au", shop_name="Gameology"))
        self.assertTrue(is_non_us_shopify_store(shop_domain="shop.co.uk", shop_name="UK TCG"))
        self.assertTrue(is_non_us_shopify_store(shop_domain="grey-ogre-games-singapore.myshopify.com", shop_name="Grey Ogre Games"))
        self.assertTrue(is_non_us_shopify_store(shop_domain="example-ca.myshopify.com", shop_name="Maple TCG"))

        self.assertFalse(is_non_us_shopify_store(shop_domain="stompinggroundstcg.com", shop_name="Stomping Grounds"))
        self.assertFalse(is_non_us_shopify_store(shop_domain="levelupgamesmd.com", shop_name="Level Up Games MD"))
        self.assertFalse(is_non_us_shopify_store(shop_domain="true-believers-llc.myshopify.com", shop_name="True Believers"))

    def test_extract_finish_and_condition(self):
        self.assertEqual(extract_single_finish("Rhystic Study [Prophecy]"), "nonfoil")
        self.assertEqual(extract_single_finish("FOIL The One Ring (Borderless)"), "foil")
        self.assertEqual(extract_single_finish("Sheoldred (Step-and-Compleat Foil)"), "foil")
        self.assertEqual(extract_single_finish("Atraxa (Foil Etched) [ONE]"), "etched")

        self.assertEqual(extract_single_condition("Rhystic Study [Prophecy]"), "NM")
        self.assertEqual(extract_single_condition("Rhystic Study (Prophecy) Light Play"), "LP")
        self.assertEqual(extract_single_condition("Rhystic Study (Prophecy) Medium Play"), "MP")
        self.assertEqual(extract_single_condition("Rhystic Study (Prophecy) Heavy Play"), "HP")
        self.assertEqual(extract_single_condition("Rhystic Study Damaged"), "DMG")

    def test_match_single_offer_accepts_valid_real_titles(self):
        r1 = match_single_offer(
            "Rhystic Study [Prophecy]",
            "rhystic-study-prophecy",
            "Rhystic Study",
            finish="nonfoil",
            is_any_version=True,
        )
        self.assertTrue(r1.matched)
        self.assertEqual(r1.condition, "NM")
        self.assertEqual(r1.finish, "nonfoil")

        r2 = match_single_offer(
            "MTG TCG Sheoldred, the Apocalypse 107/281 DMU NM",
            "mtg-tcg-sheoldred-the-apocalypse-107-281-dmu-nm",
            "Sheoldred, the Apocalypse",
            set_code="DMU",
            collector_number="107",
            finish="nonfoil",
            is_any_version=False,
        )
        self.assertTrue(r2.matched)

        r3 = match_single_offer(
            "The One Ring (Borderless Alternate Art) [The Lord of the Rings: Tales of Middle-Earth]",
            "the-one-ring-borderless-alternate-art",
            "The One Ring",
            finish="nonfoil",
            is_any_version=True,
        )
        self.assertTrue(r3.matched)

        r4 = match_single_offer(
            "Delver of Secrets [Innistrad Remastered] LP",
            "delver-of-secrets-inr-lp",
            "Delver of Secrets // Insectile Aberration",
            finish="nonfoil",
            is_any_version=True,
        )
        self.assertTrue(r4.matched)
        self.assertEqual(r4.condition, "LP")

        self.assertIn("Magic the Gathering", build_single_search_query("Rhystic Study"))
        self.assertIn("PCY", build_single_search_query("Rhystic Study", set_code="PCY", is_any_version=False))

    def test_match_single_offer_rejects_bad_matches(self):
        # Different card containing target substring
        self.assertFalse(
            match_single_offer(
                "One Ring to Rule Them All (Showcase Scrolls)",
                "one-ring-to-rule-them-all",
                "The One Ring",
                finish="any",
            ).matched
        )
        # Proxy
        self.assertFalse(
            match_single_offer(
                "Sheoldred, the Apocalypse | Premium MTG Proxy",
                "sheoldred-the-apocalypse-premium-mtg-proxy",
                "Sheoldred, the Apocalypse",
                finish="nonfoil",
            ).matched
        )
        # Sealed retail tin
        self.assertFalse(
            match_single_offer(
                "Magic: The Gathering - LTR Retail Tin - The One Ring",
                "ltr-retail-tin-the-one-ring",
                "The One Ring",
                finish="nonfoil",
            ).matched
        )
        # Foreign card
        self.assertFalse(
            match_single_offer(
                "Rhystic Study Japanese [Prophecy]",
                "rhystic-study-jpn",
                "Rhystic Study",
                finish="nonfoil",
            ).matched
        )
        # HP condition rejected
        self.assertFalse(
            match_single_offer(
                "Rhystic Study (Prophecy) Heavy Play",
                "rhystic-study-prophecy-heavy-play",
                "Rhystic Study",
                finish="nonfoil",
            ).matched
        )
        # Finish mismatch
        self.assertFalse(
            match_single_offer(
                "FOIL The One Ring (Borderless)",
                "foil-the-one-ring-borderless",
                "The One Ring",
                finish="nonfoil",
            ).matched
        )
        # Wrong set on specific printing
        self.assertFalse(
            match_single_offer(
                "Rhystic Study [Prophecy]",
                "rhystic-study-prophecy",
                "Rhystic Study",
                set_code="WOT",
                set_name="Wilds of Eldraine: Enchanting Tales",
                is_any_version=False,
            ).matched
        )
        # Wrong collector number on specific printing
        self.assertFalse(
            match_single_offer(
                "Sheoldred, the Apocalypse (DMU-436) [Dominaria United]",
                "sheoldred-the-apocalypse-dmu-436",
                "Sheoldred, the Apocalypse",
                set_code="DMU",
                set_name="Dominaria United",
                collector_number="107",
                finish="any",
                is_any_version=False,
            ).matched
        )


class ShopifySinglesProviderTests(unittest.TestCase):
    def test_find_single_offers_filters_non_us_direct_proxies_and_floor(self):
        products = [
            _product(
                1,
                "Rhystic Study [Prophecy]",
                "rhystic-study-prophecy",
                6150,
                "gid://shopify/Shop/101",
                "Stomping Grounds",
                "stompinggroundstcg.com",
                "https://singles.stompinggroundstcg.com/products/rhystic-study",
            ),
            _product(
                2,
                "Rhystic Study [Prophecy]",
                "rhystic-study-prophecy-2",
                5900,
                "gid://shopify/Shop/202",
                "Cool US LGS",
                "cooluslgs.myshopify.com",
                "https://cooluslgs.com/products/rhystic-study",
            ),
            _product(
                3,
                "Rhystic Study [Prophecy]",
                "rhystic-study-prophecy-3",
                1500,
                "gid://shopify/Shop/303",
                "Sketchy Shop",
                "sketchy.shop",
                "https://sketchy.shop/products/rhystic-study",
            ),
            _product(
                4,
                "Rhystic Study | Premium MTG Proxy",
                "rhystic-study-proxy",
                499,
                "gid://shopify/Shop/404",
                "Proxy Co",
                "proxyco.com",
                "https://proxyco.com/products/rhystic-study",
            ),
            _product(
                5,
                "Rhystic Study [Prophecy]",
                "rhystic-study-ca",
                5200,
                "gid://shopify/Shop/505",
                "Face to Face Games",
                "facetofacegames.com",
                "https://facetofacegames.com/products/rhystic-study",
            ),
            _product(
                6,
                "Rhystic Study [Prophecy]",
                "rhystic-study-mm",
                5800,
                "gid://shopify/Shop/606",
                "Mighty Meeple",
                "mightymeeple.com",
                "https://mightymeeple.com/products/rhystic-study",
            ),
        ]

        provider = ShopifyCatalogProvider(min_request_interval=0.0)
        with patch.object(provider, "_call_search_catalog", return_value=_catalog_resp(products)["result"]["structuredContent"]):
            res = provider.find_single_offers(
                "Rhystic Study",
                finish="nonfoil",
                is_any_version=True,
                market_price=60.0,
                trusted_shops=[{"name": "Stomping Grounds", "domain": "stompinggroundstcg.com", "shop_gid": ""}],
                blocked_shops=[],
            )

        self.assertIsNotNone(res["best_trusted"])
        self.assertEqual(res["best_trusted"]["vendor_name"], "Shop · Stomping Grounds")
        self.assertEqual(res["best_trusted"]["price"], 61.50)
        self.assertEqual(res["best_trusted"]["condition"], "NM")
        self.assertTrue(res["best_trusted"]["in_stock"])

        self.assertIsNotNone(res["best_unverified"])
        self.assertEqual(res["best_unverified"]["vendor_name"], "Shop (unverified) · Cool US LGS")
        self.assertEqual(res["best_unverified"]["price"], 59.00)
        self.assertFalse(res["best_unverified"]["in_stock"])

        self.assertEqual(len(res["suspicious_offers"]), 1)
        self.assertEqual(res["suspicious_offers"][0]["shop_name"], "Sketchy Shop")


class SupplyLiquidityAndIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_liq.db")
        self.app = create_app(
            {
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
                "SECRET_KEY": "test-liq-secret",
            }
        )
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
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

    def test_supply_liquidity_states_and_store_filtering(self):
        with self.app.app_context():
            unpolled = WatchlistItem(user_id=self.user_id, name="Unpolled Card", finish="nonfoil")
            db.session.add(unpolled)
            db.session.flush()
            self.assertEqual(unpolled.supply_liquidity["status"], "unknown")
            self.assertIsNone(unpolled.supply_liquidity["label"])

            scarce = WatchlistItem(user_id=self.user_id, name="Scarce Card", finish="nonfoil", target_price=50.0)
            db.session.add(scarce)
            db.session.flush()
            db.session.add_all([
                VendorPrice(watchlist_id=scarce.id, vendor_name="Card Kingdom", price=45.0, condition="NM", in_stock=True),
                VendorPrice(watchlist_id=scarce.id, vendor_name="TCGplayer", price=44.0, condition="NM", in_stock=True),
                VendorPrice(watchlist_id=scarce.id, vendor_name="eBay", price=46.0, condition="NM", in_stock=True),
                VendorPrice(watchlist_id=scarce.id, vendor_name="Shop (unverified) · Random", price=40.0, condition="Unverified", in_stock=False),
            ])
            db.session.commit()
            liq_s = scarce.supply_liquidity
            self.assertEqual(liq_s["status"], "scarce")
            self.assertEqual(liq_s["in_stock_count"], 1)
            self.assertEqual(liq_s["nm_in_stock_count"], 1)
            self.assertEqual(liq_s["tracked_store_count"], 7)

            # Adding trusted Shop store moves to limited & expands denominator
            db.session.add(VendorPrice(watchlist_id=scarce.id, vendor_name="Shop · Stomping Grounds", price=48.0, condition="LP", in_stock=True))
            db.session.commit()
            db.session.refresh(scarce)
            liq_l = scarce.supply_liquidity
            self.assertEqual(liq_l["status"], "limited")
            self.assertEqual(liq_l["in_stock_count"], 2)
            self.assertEqual(liq_l["nm_in_stock_count"], 1)
            self.assertEqual(liq_l["tracked_store_count"], 8)

            # Adding 2 more dedicated stores -> easy (4/8)
            db.session.add_all([
                VendorPrice(watchlist_id=scarce.id, vendor_name="ManaPool", price=44.0, condition="NM", in_stock=True),
                VendorPrice(watchlist_id=scarce.id, vendor_name="Star City Games", price=49.0, condition="NM", in_stock=True),
            ])
            db.session.commit()
            db.session.refresh(scarce)
            self.assertEqual(scarce.supply_liquidity["status"], "easy")

            # Sealed out_of_stock
            sealed = WatchlistItem(user_id=self.user_id, name="Sealed Box", finish="sealed", tcgplayer_product_id=12345)
            db.session.add(sealed)
            db.session.flush()
            db.session.add(VendorPrice(watchlist_id=sealed.id, vendor_name="Card Kingdom", price=120.0, condition="Unopened", in_stock=False))
            db.session.commit()
            self.assertEqual(sealed.supply_liquidity["status"], "out_of_stock")
            self.assertEqual(sealed.supply_liquidity["tracked_store_count"], 5)

    def test_deal_engine_gates_shopify_singles_and_discord_supply_field(self):
        with self.app.app_context():
            cheap = WatchlistItem(user_id=self.user_id, name="Sol Ring", finish="nonfoil", target_price=2.0)
            expensive = WatchlistItem(user_id=self.user_id, name="Rhystic Study", finish="nonfoil", target_price=65.0)
            db.session.add_all([cheap, expensive])
            db.session.commit()
            exp_id = expensive.id

            engine = DealEngine()
            with patch.object(engine.scryfall, "get_cheapest_tcgplayer_price", return_value={"price": 2.0, "market_price": 2.0, "product_url": "https://tcgplayer.com/sol"}), \
                 patch.object(engine.mightymeeple, "search_card", return_value=None), \
                 patch.object(engine.ebay, "search_card", return_value=None), \
                 patch.object(engine.cardkingdom_singles, "search_card", return_value=None), \
                 patch.object(engine.starcitygames, "search_card", return_value=None), \
                 patch.object(engine.coolstuffinc, "search_card", return_value=None), \
                 patch.object(engine.getsomegame, "search_card", return_value=None), \
                 patch.object(engine.twistoffategames, "search_card", return_value=None), \
                 patch.object(engine.manapool, "search_card", return_value=None), \
                 patch.object(engine.shopify_catalog, "find_single_offers") as mock_shop_single:
                engine.poll_card(cheap, notify=False, fast_mode=False)
                self.assertFalse(mock_shop_single.called)

            with patch.object(engine.scryfall, "get_cheapest_tcgplayer_price", return_value={"price": 60.0, "market_price": 60.0, "product_url": "https://tcgplayer.com/rhystic"}), \
                 patch.object(engine.mightymeeple, "search_card", return_value=None), \
                 patch.object(engine.ebay, "search_card", return_value=None), \
                 patch.object(engine.cardkingdom_singles, "search_card", return_value=None), \
                 patch.object(engine.starcitygames, "search_card", return_value=None), \
                 patch.object(engine.coolstuffinc, "search_card", return_value=None), \
                 patch.object(engine.getsomegame, "search_card", return_value=None), \
                 patch.object(engine.twistoffategames, "search_card", return_value=None), \
                 patch.object(engine.manapool, "search_card", return_value=None), \
                 patch.object(engine.shopify_catalog, "find_single_offers", return_value={
                     "best_trusted": {
                         "vendor_name": "Shop · Stomping Grounds",
                         "price": 61.50,
                         "condition": "NM",
                         "in_stock": True,
                         "product_url": "https://singles.stompinggroundstcg.com/products/rhystic-study",
                         "search_url": "https://stompinggroundstcg.com",
                     },
                     "best_unverified": {
                         "vendor_name": "Shop (unverified) · Cool US LGS",
                         "price": 59.00,
                         "condition": "Unverified",
                         "in_stock": False,
                         "product_url": "https://cooluslgs.com/products/rhystic-study",
                         "search_url": "https://cooluslgs.com",
                     },
                 }) as mock_shop_single:
                engine.poll_card(expensive, notify=False, fast_mode=False)
                self.assertTrue(mock_shop_single.called)

            refreshed = db.session.get(WatchlistItem, exp_id)
            names = {vp.vendor_name for vp in refreshed.vendor_prices}
            self.assertIn("Shop · Stomping Grounds", names)
            self.assertIn("Shop (unverified) · Cool US LGS", names)

            best = refreshed.best_vendor
            captured = {}
            def _fake_post(url, json=None, timeout=10):
                captured["payload"] = json
                r = MagicMock(status_code=204)
                return r
            with patch("deal_engine.requests.post", side_effect=_fake_post):
                ok = engine.send_discord_deal_alert(
                    item=refreshed,
                    best_vendor=best,
                    savings_amount=5.0,
                    savings_percent=7.7,
                    webhook_url="https://discord.com/api/webhooks/123/abc",
                    fast_mode=True,
                )
            self.assertTrue(ok)
            field_names = [f["name"] for f in captured["payload"]["embeds"][0]["fields"]]
            self.assertIn("Supply", field_names)

    def test_ui_promotion_and_mcp_scarce_filter(self):
        uid = self._login()
        with self.app.app_context():
            card = WatchlistItem(user_id=uid, name="Rhystic Study", finish="nonfoil", target_price=65.0)
            easy_card = WatchlistItem(user_id=uid, name="Sol Ring", finish="nonfoil", target_price=2.0)
            db.session.add_all([card, easy_card])
            db.session.flush()
            unv = VendorPrice(
                watchlist_id=card.id,
                vendor_name="Shop (unverified) · Cool US LGS",
                price=59.0,
                condition="Unverified",
                in_stock=False,
                product_url="https://cooluslgs.com/products/rhystic-study",
            )
            db.session.add_all([
                unv,
                VendorPrice(watchlist_id=card.id, vendor_name="Card Kingdom", price=62.0, condition="NM", in_stock=True),
                VendorPrice(watchlist_id=easy_card.id, vendor_name="Card Kingdom", price=1.9, condition="NM", in_stock=True),
                VendorPrice(watchlist_id=easy_card.id, vendor_name="ManaPool", price=1.8, condition="NM", in_stock=True),
                VendorPrice(watchlist_id=easy_card.id, vendor_name="Star City Games", price=2.0, condition="NM", in_stock=True),
                VendorPrice(watchlist_id=easy_card.id, vendor_name="CoolStuffInc", price=1.95, condition="NM", in_stock=True),
            ])
            db.session.commit()
            unv_id = unv.id

        r_idx = self.client.get("/")
        self.assertEqual(r_idx.status_code, 200)
        idx_html = r_idx.data.decode("utf-8")
        self.assertIn("scarce_supply", idx_html)
        self.assertIn("Scarce (1/7)", idx_html)
        self.assertIn("Cool US LGS", idx_html)
        self.assertIn("trustShopifyStore", idx_html)

        r_deals = self.client.get("/deals")
        self.assertEqual(r_deals.status_code, 200)
        deals_html = r_deals.data.decode("utf-8")
        self.assertIn("Scarce (1/7)", deals_html)

        r_trust = self.client.post(
            "/api/sealed/trusted-shops/add",
            data=json.dumps({"name": "Cool US LGS", "domain": "cooluslgs.com", "vendor_price_id": unv_id}),
            content_type="application/json",
        )
        self.assertEqual(r_trust.status_code, 200)
        self.assertTrue(r_trust.get_json()["promoted"])
        with self.app.app_context():
            promoted_vp = db.session.get(VendorPrice, unv_id)
            self.assertEqual(promoted_vp.vendor_name, "Shop · Cool US LGS")
            self.assertEqual(promoted_vp.condition, "NM")
            self.assertTrue(promoted_vp.in_stock)

            # Test MCP scarce_only filter (now card has 2 stores -> limited, 0 scarce)
            user = db.session.get(User, uid)
            mcp_raw = execute_mcp_tool(user, "get_watchlist", {"scarce_only": True})
            mcp_res = mcp_raw.get("structuredContent") or json.loads(mcp_raw["content"][0]["text"])
            self.assertEqual(mcp_res["summary"]["scarce_count"], 0)
            self.assertEqual(len(mcp_res["watchlist"]), 0)


if __name__ == "__main__":
    unittest.main()
