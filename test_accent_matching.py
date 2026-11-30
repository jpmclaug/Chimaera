"""
Unit tests for Unicode accent normalization, mojibake repair, and flexible MTG card matching.
"""

import unittest
from unittest.mock import MagicMock, patch

from card_utils import (
    card_identity_key,
    card_names_match,
    fix_mojibake,
    get_card_match_keys,
    normalize_card_name,
    strip_accents,
    strip_variant_suffixes,
    tcg_product_name_variants,
)
from providers.ebay import EbayProvider
from providers.edhrec import EDHRECProvider
from providers.mightymeeple import MightyMeepleProvider
from providers.scryfall import ScryfallProvider
from deck_parser import DeckParser
from inventory_manager import InventoryManager
from deck_upgrade_engine import DualTierUpgradeEngine


class TestCardUtils(unittest.TestCase):
    """Tests for card_utils normalization, mojibake repair, and matching."""

    def test_fix_mojibake(self):
        # UTF-8 encoded 'ó' decoded as Latin-1 gives 'Ã³'
        self.assertEqual(fix_mojibake("Gl\u00c3\u00b3in the Mighty // Easy Pickings"), "Glóin the Mighty // Easy Pickings")
        self.assertEqual(fix_mojibake("Mj\u00c3\u00b6lnir, Hammer of Thor"), "Mjölnir, Hammer of Thor")
        self.assertEqual(fix_mojibake("D\u00c3\u00a1in Ironfoot"), "Dáin Ironfoot")
        self.assertEqual(fix_mojibake("The Balrog, Flame of Ud\u00c3\u00bbn"), "The Balrog, Flame of Udûn")
        # Regular text remains untouched
        self.assertEqual(fix_mojibake("Sol Ring"), "Sol Ring")
        self.assertEqual(fix_mojibake(""), "")
        self.assertEqual(fix_mojibake(None), "")

    def test_strip_accents(self):
        self.assertEqual(strip_accents("Glóin the Mighty"), "Gloin the Mighty")
        self.assertEqual(strip_accents("Mjölnir, Hammer of Thor"), "Mjolnir, Hammer of Thor")
        self.assertEqual(strip_accents("Dáin Ironfoot"), "Dain Ironfoot")
        self.assertEqual(strip_accents("Fíli and Kíli, Joyous"), "Fili and Kili, Joyous")
        self.assertEqual(strip_accents("Lothlórien Lookout"), "Lothlorien Lookout")
        self.assertEqual(strip_accents("The Balrog, Flame of Udûn"), "The Balrog, Flame of Udun")
        # Mojibake string stripped of accents
        self.assertEqual(strip_accents("Gl\u00c3\u00b3in the Mighty"), "Gloin the Mighty")

    def test_normalize_card_name(self):
        # Curly apostrophes and quotes
        self.assertEqual(normalize_card_name("Thorin, King of Durin\u2019s Folk"), "Thorin, King of Durin's Folk")
        # Foil tag and set code
        self.assertEqual(normalize_card_name("Glóin the Mighty *F*"), "Glóin the Mighty")
        # DFC / Adventure slashes
        self.assertEqual(normalize_card_name("Glóin the Mighty/Easy Pickings"), "Glóin the Mighty // Easy Pickings")
        self.assertEqual(normalize_card_name("Delver of Secrets // Insectile Aberration"), "Delver of Secrets // Insectile Aberration")
        # With strip_diacritics
        self.assertEqual(normalize_card_name("Glóin the Mighty", strip_diacritics=True), "Gloin the Mighty")

    def test_get_card_match_keys(self):
        keys = get_card_match_keys("Glóin the Mighty // Easy Pickings")
        self.assertIn("glóin the mighty // easy pickings", keys)
        self.assertIn("gloin the mighty // easy pickings", keys)
        self.assertIn("glóin the mighty", keys)
        self.assertIn("gloin the mighty", keys)

    def test_card_names_match(self):
        # Accent variations
        self.assertTrue(card_names_match("Glóin the Mighty", "gloin the mighty"))
        self.assertTrue(card_names_match("Gloin the Mighty", "Glóin the Mighty"))
        # Front face vs full adventure name
        self.assertTrue(card_names_match("Glóin the Mighty // Easy Pickings", "gloin the mighty"))
        self.assertTrue(card_names_match("gloin the mighty", "Glóin the Mighty // Easy Pickings"))
        self.assertTrue(card_names_match("Glóin the Mighty // Easy Pickings", "Gloin the Mighty // Easy Pickings"))
        # Mojibake vs clean
        self.assertTrue(card_names_match("Gl\u00c3\u00b3in the Mighty // Easy Pickings", "gloin the mighty"))
        # Non-matching
        self.assertFalse(card_names_match("Glóin the Mighty", "Gimli, Counter of Kills"))
        self.assertFalse(card_names_match(None, "Sol Ring"))


class TestEDHRECAccentSlug(unittest.TestCase):
    """Tests for EDHREC slug generation with accented names."""

    def test_edhrec_slug_with_accents(self):
        self.assertEqual(EDHRECProvider.normalize_slug("Glóin, Dwarf Emissary"), "gloin-dwarf-emissary")
        self.assertEqual(EDHRECProvider.normalize_slug("Glóin the Mighty // Easy Pickings"), "gloin-the-mighty")
        self.assertEqual(EDHRECProvider.normalize_slug("Gl\u00c3\u00b3in the Mighty"), "gloin-the-mighty")
        self.assertEqual(EDHRECProvider.normalize_slug("The Balrog, Flame of Udûn"), "the-balrog-flame-of-udun")
        self.assertEqual(EDHRECProvider.normalize_slug("Mjölnir, Hammer of Thor"), "mjolnir-hammer-of-thor")


class TestDeckParserAccents(unittest.TestCase):
    """Tests for text decklist parser handling accented lines."""

    def test_parse_text_with_accents_and_set_tags(self):
        raw = """
1 Glóin the Mighty // Easy Pickings (HOB) 99 *F*
4 Dáin Ironfoot (LTC) 123
1 Mjölnir, Hammer of Thor
1 Fíli the Pathfinder
"""
        result = DeckParser.parse_text(raw)
        cards = result["cards"]
        self.assertEqual(len(cards), 4)

        gloin = next(c for c in cards if "easy pickings" in c["name"].lower())
        self.assertEqual(gloin["name"], "Glóin the Mighty // Easy Pickings")
        self.assertEqual(gloin["quantity"], 1)
        self.assertEqual(gloin["set_code"], "HOB")
        self.assertEqual(gloin["collector_number"], "99")

        dain = next(c for c in cards if "dain" in strip_accents(c["name"]).lower())
        self.assertEqual(dain["name"], "Dáin Ironfoot")
        self.assertEqual(dain["quantity"], 4)
        self.assertEqual(dain["set_code"], "LTC")
        self.assertEqual(dain["collector_number"], "123")


class TestScryfallAccentResolution(unittest.TestCase):
    """Tests for ScryfallProvider multi-key indexing and fallback lookup."""

    def test_index_card_in_map_keys(self):
        scryfall = ScryfallProvider()
        found_map = {}
        formatted = {
            "name": "Glóin the Mighty // Easy Pickings",
            "mana_cost": "{3}{R} // {2}{R}",
            "type_line": "Legendary Creature — Dwarf Warrior // Sorcery — Adventure",
        }
        scryfall._index_card_in_map(found_map, formatted, extra_names=["Gl\u00c3\u00b3in the Mighty // Easy Pickings"])

        # Check all possible lookup keys find the card
        self.assertIn("glóin the mighty // easy pickings", found_map)
        self.assertIn("gloin the mighty // easy pickings", found_map)
        self.assertIn("glóin the mighty", found_map)
        self.assertIn("gloin the mighty", found_map)

    @patch("requests.Session.get")
    def test_get_card_named_fallback(self, mock_get):
        # Simulate exact lookup with accent failing, but unaccented lookup succeeding
        def side_effect(url, params=None, **kwargs):
            mock_resp = MagicMock()
            if params and params.get("exact") == "Gloin the Mighty":
                mock_resp.status_code = 200
                mock_resp.json.return_value = {
                    "name": "Glóin the Mighty // Easy Pickings",
                    "mana_cost": "{3}{R}",
                    "type_line": "Legendary Creature — Dwarf Warrior",
                    "card_faces": [],
                }
            elif params and params.get("exact") == "Glóin the Mighty":
                mock_resp.status_code = 404
                mock_resp.json.return_value = {"details": "Not found"}
            else:
                mock_resp.status_code = 404
                mock_resp.json.return_value = {"details": "Not found"}
            return mock_resp

        mock_get.side_effect = side_effect
        scryfall = ScryfallProvider()
        card = scryfall.get_card_named("Glóin the Mighty")
        self.assertIsNotNone(card)
        self.assertEqual(card["name"], "Glóin the Mighty // Easy Pickings")


class TestUpgradeEngineAccentMatching(unittest.TestCase):
    """Tests for DualTierUpgradeEngine matching cards in deck and inventory with accents."""

    def test_is_card_in_deck_accent_insensitive(self):
        deck_cards = [
            {"name": "Glóin the Mighty // Easy Pickings", "quantity": 1}
        ]
        deck_cards_set = set()
        for c in deck_cards:
            deck_cards_set.update(get_card_match_keys(c["name"]))

        # Check various query representations
        self.assertTrue(DualTierUpgradeEngine._is_card_in_deck("gloin the mighty", deck_cards_set))
        self.assertTrue(DualTierUpgradeEngine._is_card_in_deck("Glóin the Mighty", deck_cards_set))
        self.assertTrue(DualTierUpgradeEngine._is_card_in_deck("Gloin the Mighty // Easy Pickings", deck_cards_set))
        self.assertTrue(DualTierUpgradeEngine._is_card_in_deck("Glóin the Mighty // Easy Pickings", deck_cards_set))
        self.assertFalse(DualTierUpgradeEngine._is_card_in_deck("Gimli, Mournful Avenger", deck_cards_set))


class TestVariantAndStoreAccentMatching(unittest.TestCase):
    """Tests borderless/showcase variant stripping, Mighty Meeple SKU/set logic, Scryfall, and eBay."""

    def test_variant_helpers_and_identity_keys(self):
        self.assertEqual(strip_variant_suffixes("Dain's Company (Borderless)"), "Dain's Company")
        self.assertEqual(strip_variant_suffixes("Dress Down (Showcase) [Modern Horizons 2]"), "Dress Down")
        self.assertEqual(strip_variant_suffixes("Preordain (1719)"), "Preordain")
        # UB alias parenthetical preserved unless strip_all_parens=True
        self.assertEqual(strip_variant_suffixes("Hadoken (Lightning Bolt)"), "Hadoken (Lightning Bolt)")
        self.assertEqual(strip_variant_suffixes("Hadoken (Lightning Bolt)", strip_all_parens=True), "Hadoken")

        self.assertEqual(card_identity_key("Dáin's Company"), "dain's company")
        self.assertEqual(card_identity_key("Dain's Company (Borderless)"), "dain's company")
        self.assertEqual(card_identity_key("Glóin the Mighty // Easy Pickings"), "gloin the mighty")
        self.assertTrue(card_names_match("Dáin's Company", "Dain's Company (Borderless)"))
        self.assertTrue(card_names_match("Dáin Ironfoot", "Dain Ironfoot (Extended Art)"))

        tcg_terms = tcg_product_name_variants("Dáin Ironfoot")
        self.assertEqual(tcg_terms[0], "Dain Ironfoot")
        self.assertIn("Dáin Ironfoot", tcg_terms)
        self.assertIn("Dain Ironfoot (Borderless)", tcg_terms)
        self.assertIn("Dain Ironfoot (Showcase)", tcg_terms)
        self.assertIn("Dain Ironfoot (Extended Art)", tcg_terms)

    @patch("requests.Session.request")
    def test_scryfall_collection_and_named_strip_variants(self, mock_req):
        ScryfallProvider._card_cache.clear()

        def fake_req(method, url, **kwargs):
            resp = MagicMock(status_code=200)
            if "/cards/collection" in url:
                sents = [x["name"] for x in kwargs["json"]["identifiers"]]
                self.assertIn("Dain's Company", sents)
                self.assertIn("Dress Down", sents)
                resp.json.return_value = {
                    "data": [
                        {"name": "Dáin's Company", "mana_cost": "{R}{W}", "type_line": "Creature", "card_faces": []},
                        {"name": "Dress Down", "mana_cost": "{1}{U}", "type_line": "Enchantment", "card_faces": []},
                    ],
                    "not_found": [],
                }
                return resp
            resp.status_code = 404
            return resp

        mock_req.side_effect = fake_req
        sf = ScryfallProvider()
        found_map, unresolved = sf.get_cards_collection(["Dain's Company (Borderless)", "Dress Down (Showcase)"])
        self.assertEqual(unresolved, [])
        self.assertEqual(found_map["dain's company (borderless)"]["name"], "Dáin's Company")
        self.assertEqual(found_map["dress down (showcase)"]["name"], "Dress Down")

    def test_mightymeeple_sku_suggest_set_normalization_and_wrong_set_guard(self):
        MightyMeepleProvider._variant_cache.clear()
        mock_sess = MagicMock()

        def fake_get(url, timeout=8, **kwargs):
            resp = MagicMock(status_code=200, headers={}, text="{}")
            if "suggest.json" in url and "SPG-44-" in url:
                resp.json.return_value = {
                    "resources": {
                        "results": {
                            "products": [
                                {
                                    "title": "Solitude (Borderless) [Modern Horizons 3 Special Guests]",
                                    "handle": "solitude-borderless-spg",
                                    "available": True,
                                    "price": "39.90",
                                    "url": "/products/solitude-borderless-spg",
                                }
                            ]
                        }
                    }
                }
                return resp
            if url.endswith("solitude-borderless-spg.js"):
                resp.json.return_value = {
                    "variants": [{"title": "Near Mint", "sku": "SPG-44-EN-NF-1", "price": 3990, "available": True}]
                }
                return resp
            resp.json.return_value = {"resources": {"results": {"products": []}}, "variants": []}
            return resp

        mock_sess.get.side_effect = fake_get
        mm = MightyMeepleProvider(session=mock_sess)
        res = mm.search_card("Solitude", set_name="Special Guests", set_code="SPG", collector_number="044", finish="nonfoil")
        self.assertTrue(res["in_stock"])
        self.assertEqual(res["price"], 39.90)
        self.assertIn("solitude-borderless-spg", res["product_url"])

        # Colon/Eternal-Legal set matching ('The Hobbit Eternal' -> '[The Hobbit: Eternal-Legal]')
        hoc_prods = [
            {"title": "Dain of the Ancient Halls (Extended Art) [The Hobbit: Eternal-Legal]", "handle": "dain-hoc", "available": True},
            {"title": "Dain Ironfoot [The Hobbit]", "handle": "dain-hob", "available": True},
        ]
        matched_hoc = mm._filter_products(hoc_prods, "Dáin of the Ancient Halls", "The Hobbit Eternal", "HOC", None, fast_mode=True)
        self.assertEqual([p["handle"] for p in matched_hoc], ["dain-hoc"])

        # Wrong-set fallback guard ('MH2' must not fall back to '[Modern Horizons 3]')
        wrong_set_prods = [
            {"title": "Dress Down (Retro) [Modern Horizons 3]", "handle": "dress-down-mh3", "available": True},
        ]
        matched_mh2 = mm._filter_products(wrong_set_prods, "Dress Down", "Modern Horizons 2", "MH2", "334", fast_mode=True)
        self.assertEqual(matched_mh2, [])

    def test_ebay_accent_folding(self):
        ebay = EbayProvider()
        q = ebay.build_search_query("Dáin Ironfoot", set_code="HOB")
        self.assertIn('"Dain Ironfoot"', q)
        self.assertTrue(ebay._is_relevant_card("MTG Dain Ironfoot Extended Art The Hobbit NM", "Dáin Ironfoot"))


if __name__ == "__main__":
    unittest.main()
