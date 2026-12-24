import pytest
from unittest.mock import MagicMock, patch
from providers.tcgplayer_lots import TCGplayerLotProvider


class DummyWatchlistItem:
    def __init__(
        self,
        id,
        name,
        target_price=None,
        market_price=None,
        lowest_in_stock_price=None,
        tag=None,
        set_code="ANY",
        collector_number=None,
        finish=None,
        scryfall_id=None,
    ):
        self.id = id
        self.name = name
        self.target_price = target_price
        self.market_price = market_price
        self.lowest_in_stock_price = lowest_in_stock_price
        self.tag = tag
        self.set_code = set_code
        self.collector_number = collector_number
        self.finish = finish
        self.scryfall_id = scryfall_id
        self.image_uri = f"https://c1.scryfall.com/{name}.jpg"
        self.in_binder = False
        self.binder_count = 0


@pytest.fixture
def lot_provider():
    return TCGplayerLotProvider()


def test_evaluate_listing_decent_price_decent_10(lot_provider):
    # Case 1: At or below target price qualifies regardless of market
    qualifies, label, delta = lot_provider.evaluate_listing_decent_price(
        listing_price=10.0, market_price=15.0, target_price=12.0, tolerance_mode="decent_10"
    )
    assert qualifies is True
    assert "Target Price" in label

    # Case 2: Within 10% of market when target is None
    qualifies, label, delta = lot_provider.evaluate_listing_decent_price(
        listing_price=10.50, market_price=10.0, target_price=None, tolerance_mode="decent_10"
    )
    assert qualifies is True
    assert delta == 5.0

    # Case 3: More than 10% above market and target is lower
    qualifies, label, delta = lot_provider.evaluate_listing_decent_price(
        listing_price=15.0, market_price=10.0, target_price=8.0, tolerance_mode="decent_10"
    )
    assert qualifies is False
    assert delta == 50.0

    # Case 4: Overpriced placeholder (e.g. $19.99 for a $0.50 card)
    qualifies, label, delta = lot_provider.evaluate_listing_decent_price(
        listing_price=19.99, market_price=0.50, target_price=0.60, tolerance_mode="decent_10"
    )
    assert qualifies is False


def test_evaluate_listing_fancy_treatment_vs_baseline_cheapest_market(lot_provider):
    """
    Verifies that a fancy/special edition (e.g. Masterpiece, Serialized, Showcase)
    listed at $15.00 on a $20.00 edition does NOT qualify as a deal when the
    regular baseline version of the card is $1.50.
    """
    # Case 1: Fancy version listed at $15 (market of that edition is $20), but base card is $1.50
    qualifies, label, delta = lot_provider.evaluate_listing_decent_price(
        listing_price=15.00,
        market_price=20.00,
        target_price=2.00,
        tolerance_mode="decent_10",
        baseline_cheapest_market=1.50,
    )
    assert qualifies is False
    assert delta == 900.0  # +900% compared to baseline market price of $1.50

    # Case 2: Regular version listed at $1.40 on a $1.50 base card
    qualifies, label, delta = lot_provider.evaluate_listing_decent_price(
        listing_price=1.40,
        market_price=1.50,
        target_price=2.00,
        tolerance_mode="decent_10",
        baseline_cheapest_market=1.50,
    )
    assert qualifies is True
    assert delta == -6.7  # -6.7% below baseline market price


def test_evaluate_listing_decent_price_strict_market(lot_provider):
    # Exactly market price
    qualifies, _, _ = lot_provider.evaluate_listing_decent_price(
        listing_price=10.0, market_price=10.0, target_price=None, tolerance_mode="market_0"
    )
    assert qualifies is True

    # 1 cent over market
    qualifies, _, _ = lot_provider.evaluate_listing_decent_price(
        listing_price=10.01, market_price=10.0, target_price=None, tolerance_mode="market_0"
    )
    assert qualifies is False


def test_evaluate_listing_decent_price_great_deal(lot_provider):
    # 15% below market
    qualifies, label, delta = lot_provider.evaluate_listing_decent_price(
        listing_price=8.50, market_price=10.0, target_price=None, tolerance_mode="great_minus_10"
    )
    assert qualifies is True
    assert delta == -15.0

    # 5% below market does not qualify for great deal
    qualifies, _, _ = lot_provider.evaluate_listing_decent_price(
        listing_price=9.50, market_price=10.0, target_price=None, tolerance_mode="great_minus_10"
    )
    assert qualifies is False


def test_evaluate_listing_decent_price_target_only(lot_provider):
    qualifies, _, _ = lot_provider.evaluate_listing_decent_price(
        listing_price=5.00, market_price=10.0, target_price=5.00, tolerance_mode="target_only"
    )
    assert qualifies is True

    qualifies, _, _ = lot_provider.evaluate_listing_decent_price(
        listing_price=5.01, market_price=10.0, target_price=5.00, tolerance_mode="target_only"
    )
    assert qualifies is False


def test_optimize_dollar_bundle(lot_provider):
    cards = [
        {"name": "Card A", "price": 0.50},
        {"name": "Card B", "price": 1.00},
        {"name": "Card C", "price": 2.00},
        {"name": "Card D", "price": 3.00},
    ]

    # Test 1: min_threshold (e.g. $5 free shipping threshold)
    selected, total = lot_provider._optimize_dollar_bundle(cards, target_amount=3.00, bundle_type="min_threshold")
    assert total >= 3.00
    assert len(selected) == 3  # 0.50 + 1.00 + 2.00 = 3.50

    # Test 2: max_budget (e.g. max spend $2.00)
    selected, total = lot_provider._optimize_dollar_bundle(cards, target_amount=2.00, bundle_type="max_budget")
    assert total <= 2.00
    assert len(selected) == 2  # 0.50 + 1.00 = 1.50


def test_find_seller_lots_with_mocked_tcg_api(lot_provider):
    watchlist = [
        DummyWatchlistItem(1, "Sol Ring", target_price=2.00, market_price=1.80),
        DummyWatchlistItem(2, "Arcane Signet", target_price=1.00, market_price=0.80),
        DummyWatchlistItem(3, "Counterspell", target_price=1.50, market_price=1.20),
        DummyWatchlistItem(4, "Swords to Plowshares", target_price=2.00, market_price=1.50),
        DummyWatchlistItem(5, "Cultivate", target_price=0.50, market_price=0.40),
        DummyWatchlistItem(6, "Path to Exile", target_price=2.00, market_price=1.50),
    ]

    mock_search_products = [
        # Fancy Sol Ring Masterpiece ($15) AND Regular Sol Ring ($1.70)
        {
            "productName": "Sol Ring",
            "setName": "Masterpiece Series: Kaladesh Inventions",
            "productId": 999,
            "marketPrice": 650.00,
            "listings": [
                {
                    "sellerKey": "seller_abc",
                    "sellerName": "Great Card Shop",
                    "sellerRating": 99.5,
                    "sellerSales": "10000+",
                    "price": 500.00,
                    "shippingPrice": 1.49,
                    "condition": "Near Mint",
                    "printing": "Foil",
                    "quantity": 1,
                }
            ],
        },
        {
            "productName": "Sol Ring",
            "setName": "Fallout",
            "productId": 101,
            "marketPrice": 1.80,
            "listings": [
                {
                    "sellerKey": "seller_abc",
                    "sellerName": "Great Card Shop",
                    "sellerRating": 99.5,
                    "sellerSales": "10000+",
                    "price": 1.70,
                    "shippingPrice": 1.49,
                    "condition": "Near Mint",
                    "printing": "Normal",
                    "quantity": 4,
                }
            ],
        },
        {
            "productName": "Arcane Signet",
            "setName": "Commander",
            "productId": 102,
            "marketPrice": 0.80,
            "listings": [
                {"sellerKey": "seller_abc", "price": 0.75, "shippingPrice": 1.49, "condition": "Near Mint", "printing": "Normal", "quantity": 2}
            ],
        },
        {
            "productName": "Counterspell",
            "setName": "Dominaria",
            "productId": 103,
            "marketPrice": 1.20,
            "listings": [
                {"sellerKey": "seller_abc", "price": 1.10, "shippingPrice": 1.49, "condition": "Near Mint", "printing": "Normal", "quantity": 1}
            ],
        },
        {
            "productName": "Swords to Plowshares",
            "setName": "Murders",
            "productId": 104,
            "marketPrice": 1.50,
            "listings": [
                {"sellerKey": "seller_abc", "price": 1.40, "shippingPrice": 1.49, "condition": "Near Mint", "printing": "Normal", "quantity": 3}
            ],
        },
        {
            "productName": "Cultivate",
            "setName": "M21",
            "productId": 105,
            "marketPrice": 0.40,
            "listings": [
                {"sellerKey": "seller_abc", "price": 0.35, "shippingPrice": 1.49, "condition": "Near Mint", "printing": "Normal", "quantity": 5}
            ],
        },
    ]

    with patch.object(lot_provider, "_discover_sellers_for_watchlist") as mock_disc, \
         patch.object(lot_provider, "_query_seller_watchlist_inventory") as mock_inv:
        
        mock_disc.return_value = [
            {
                "sellerKey": "seller_abc",
                "sellerName": "Great Card Shop",
                "sellerRating": 99.5,
                "sellerSales": "10000+",
                "directSeller": True,
                "goldSeller": True,
            }
        ]
        mock_inv.return_value = mock_search_products

        res = lot_provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="lots",
            min_cards=5,
            price_tolerance_mode="decent_10",
        )

        assert res["success"] is True
        assert res["total_sellers_found"] == 1
        seller = res["sellers"][0]
        assert seller["sellerName"] == "Great Card Shop"
        assert seller["qualifyingCount"] == 5
        # Sol Ring chosen must be the regular $1.70 version, NOT the $500 Masterpiece!
        assert seller["subtotal"] == round(1.70 + 0.75 + 1.10 + 1.40 + 0.35, 2)
        assert seller["directSeller"] is True
        assert len(seller["cards"]) == 5

        # Verify Store URL and Multi-Card Search URL
        assert seller["storeUrl"] == "https://www.tcgplayer.com/search/magic/product?seller=seller_abc&view=grid"
        assert "seller=seller_abc" in seller["multiCardSearchUrl"]
        assert "productName=Sol+Ring" in seller["multiCardSearchUrl"]
        assert "productName=Arcane+Signet" in seller["multiCardSearchUrl"]

        # Verify card entries have storeSearchUrl
        sol_card = [c for c in seller["cards"] if c["name"] == "Sol Ring"][0]
        assert sol_card["price"] == 1.70
        assert "seller=seller_abc" in sol_card["storeSearchUrl"]
        assert "q=Sol+Ring" in sol_card["storeSearchUrl"]


def test_find_seller_lots_with_target_bundle_amount(lot_provider):
    """
    Verifies that when target_bundle_amount is set (e.g. $15):
    1. A seller with 6 cards where 5 cards sum to $14.00 and 1 card is $50.00
       returns subtotal $14.00 (NOT $64.00!), 5 cards in primary list,
       and the remaining card in otherInStockCards.
    2. A seller where only 2 cards fit under $15 is rejected when min_cards=5.
    """
    watchlist = [
        DummyWatchlistItem(1, "Card 1", target_price=5.00, market_price=2.00),
        DummyWatchlistItem(2, "Card 2", target_price=5.00, market_price=2.50),
        DummyWatchlistItem(3, "Card 3", target_price=5.00, market_price=3.00),
        DummyWatchlistItem(4, "Card 4", target_price=5.00, market_price=3.00),
        DummyWatchlistItem(5, "Card 5", target_price=5.00, market_price=3.50),
        DummyWatchlistItem(6, "Card 6", target_price=60.00, market_price=50.00),
    ]

    # Qualifying seller A: has 5 cheap cards ($14 total) + 1 expensive card ($50) = $64 total
    inventory_seller_a = [
        {"productName": "Card 1", "productId": 1, "marketPrice": 2.00, "listings": [{"sellerKey": "seller_a", "price": 2.00, "condition": "Near Mint"}]},
        {"productName": "Card 2", "productId": 2, "marketPrice": 2.50, "listings": [{"sellerKey": "seller_a", "price": 2.50, "condition": "Near Mint"}]},
        {"productName": "Card 3", "productId": 3, "marketPrice": 3.00, "listings": [{"sellerKey": "seller_a", "price": 3.00, "condition": "Near Mint"}]},
        {"productName": "Card 4", "productId": 4, "marketPrice": 3.00, "listings": [{"sellerKey": "seller_a", "price": 3.00, "condition": "Near Mint"}]},
        {"productName": "Card 5", "productId": 5, "marketPrice": 3.50, "listings": [{"sellerKey": "seller_a", "price": 3.50, "condition": "Near Mint"}]},
        {"productName": "Card 6", "productId": 6, "marketPrice": 50.00, "listings": [{"sellerKey": "seller_a", "price": 50.00, "condition": "Near Mint"}]},
    ]

    # Failing seller B: has 6 cards but only 2 cards fit under $15
    inventory_seller_b = [
        {"productName": "Card 1", "productId": 1, "marketPrice": 6.00, "listings": [{"sellerKey": "seller_b", "price": 6.00, "condition": "Near Mint"}]},
        {"productName": "Card 2", "productId": 2, "marketPrice": 8.00, "listings": [{"sellerKey": "seller_b", "price": 8.00, "condition": "Near Mint"}]},
        {"productName": "Card 3", "productId": 3, "marketPrice": 10.00, "listings": [{"sellerKey": "seller_b", "price": 10.00, "condition": "Near Mint"}]},
        {"productName": "Card 4", "productId": 4, "marketPrice": 10.00, "listings": [{"sellerKey": "seller_b", "price": 10.00, "condition": "Near Mint"}]},
        {"productName": "Card 5", "productId": 5, "marketPrice": 12.00, "listings": [{"sellerKey": "seller_b", "price": 12.00, "condition": "Near Mint"}]},
        {"productName": "Card 6", "productId": 6, "marketPrice": 15.00, "listings": [{"sellerKey": "seller_b", "price": 15.00, "condition": "Near Mint"}]},
    ]

    with patch.object(lot_provider, "_discover_sellers_for_watchlist") as mock_disc, \
         patch.object(lot_provider, "_query_seller_watchlist_inventory") as mock_inv:

        # Test Case A: Seller A qualifies with a $14 bundle
        mock_disc.return_value = [{"sellerKey": "seller_a", "sellerName": "Shop A"}]
        mock_inv.return_value = inventory_seller_a

        res_a = lot_provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="dollar_amount",
            min_cards=5,
            target_bundle_amount=15.0,
            bundle_amount_type="max_budget",
        )

        assert res_a["success"] is True
        assert res_a["total_sellers_found"] == 1
        seller_a = res_a["sellers"][0]
        # Crucial: subtotal must be the bundle total $14.00, NOT $64.00!
        assert seller_a["subtotal"] == 14.00
        assert seller_a["qualifyingCount"] == 5
        assert len(seller_a["cards"]) == 5
        assert seller_a["otherInStockCount"] == 1
        assert seller_a["otherInStockCards"][0]["name"] == "Card 6"
        assert seller_a["allStockedCount"] == 6
        assert seller_a["allStockedSubtotal"] == 64.00
        # Multi-card search URL must search for the 5 bundle cards, not Card 6
        assert "productName=Card+6" not in seller_a["multiCardSearchUrl"]
        assert "productName=Card+1" in seller_a["multiCardSearchUrl"]

        # Test Case B: Seller B cannot provide 5 cards under $15
        mock_disc.return_value = [{"sellerKey": "seller_b", "sellerName": "Shop B"}]
        mock_inv.return_value = inventory_seller_b

        res_b = lot_provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="dollar_amount",
            min_cards=5,
            target_bundle_amount=15.0,
            bundle_amount_type="max_budget",
        )
        assert res_b["success"] is True
        assert res_b["total_sellers_found"] == 0


def test_find_seller_lots_english_only_filtering(lot_provider):
    """
    Verifies that when english_only=True (default):
    1. A cheap Chinese copy ($0.50) of a card is ignored in favor of the English copy ($1.00).
    2. A foreign-only (e.g. Russian) listing is completely ignored.
    3. Every card in the resulting lot has language='English' and languageAbbreviation='EN'.
    """
    watchlist = [
        DummyWatchlistItem(1, "Lightning Bolt", target_price=2.00, market_price=1.20),
        DummyWatchlistItem(2, "Counterspell", target_price=2.00, market_price=1.50),
        DummyWatchlistItem(3, "Dark Ritual", target_price=2.00, market_price=1.50),
        DummyWatchlistItem(4, "Giant Growth", target_price=2.00, market_price=1.50),
        DummyWatchlistItem(5, "Healing Salve", target_price=2.00, market_price=1.50),
        DummyWatchlistItem(6, "Russian Only Card", target_price=2.00, market_price=1.50),
    ]

    mock_inventory = [
        # Lightning Bolt has cheap Chinese copy ($0.50) and English copy ($1.00)
        {
            "productName": "Lightning Bolt",
            "productId": 1001,
            "marketPrice": 1.20,
            "listings": [
                {
                    "sellerKey": "seller_eng",
                    "price": 0.50,
                    "language": "Chinese (Simplified)",
                    "languageAbbreviation": "CS",
                    "condition": "Near Mint",
                },
                {
                    "sellerKey": "seller_eng",
                    "price": 1.00,
                    "language": "English",
                    "languageAbbreviation": "EN",
                    "condition": "Near Mint",
                },
            ],
        },
        # Cards 2-5 are English only ($1.00 each)
        {
            "productName": "Counterspell",
            "productId": 1002,
            "marketPrice": 1.50,
            "listings": [
                {"sellerKey": "seller_eng", "price": 1.00, "language": "English", "languageAbbreviation": "EN", "condition": "Near Mint"}
            ],
        },
        {
            "productName": "Dark Ritual",
            "productId": 1003,
            "marketPrice": 1.50,
            "listings": [
                {"sellerKey": "seller_eng", "price": 1.00, "language": "English", "languageAbbreviation": "EN", "condition": "Near Mint"}
            ],
        },
        {
            "productName": "Giant Growth",
            "productId": 1004,
            "marketPrice": 1.50,
            "listings": [
                {"sellerKey": "seller_eng", "price": 1.00, "language": "English", "languageAbbreviation": "EN", "condition": "Near Mint"}
            ],
        },
        {
            "productName": "Healing Salve",
            "productId": 1005,
            "marketPrice": 1.50,
            "listings": [
                {"sellerKey": "seller_eng", "price": 1.00, "language": "English", "languageAbbreviation": "EN", "condition": "Near Mint"}
            ],
        },
        # Card 6 has ONLY a Russian listing
        {
            "productName": "Russian Only Card",
            "productId": 1006,
            "marketPrice": 1.50,
            "listings": [
                {"sellerKey": "seller_eng", "price": 0.40, "language": "Russian", "languageAbbreviation": "RU", "condition": "Near Mint"}
            ],
        },
    ]

    with patch.object(lot_provider, "_discover_sellers_for_watchlist") as mock_disc, \
         patch.object(lot_provider, "_query_seller_watchlist_inventory") as mock_inv:

        mock_disc.return_value = [{"sellerKey": "seller_eng", "sellerName": "English Only Store"}]
        mock_inv.return_value = mock_inventory

        res = lot_provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="lots",
            min_cards=5,
            english_only=True,
        )

        assert res["success"] is True
        assert res["total_sellers_found"] == 1
        seller = res["sellers"][0]
        assert seller["qualifyingCount"] == 5

        # Lightning Bolt must be the $1.00 English copy, NOT the $0.50 Chinese copy!
        bolt = [c for c in seller["cards"] if c["name"] == "Lightning Bolt"][0]
        assert bolt["price"] == 1.00
        assert bolt["language"] == "English"
        assert bolt["languageAbbreviation"] == "EN"

        # Russian card must be completely excluded
        russian_card = [c for c in seller["cards"] if c["name"] == "Russian Only Card"]
        assert len(russian_card) == 0

        # Every card in the lot must be English
        for card in seller["cards"]:
            assert card["language"] == "English"
            assert card["languageAbbreviation"] == "EN"


def test_api_tcgplayer_lots_endpoint(lot_provider):
    from app import app
    from models import db, User

    with app.test_client() as client:
        # Test unauthenticated access redirects or returns 302/401
        res = client.post("/api/deals/tcgplayer-lots", json={})
        assert res.status_code in (302, 401)

        # Authenticate via test session
        with app.app_context():
            user = User.query.first()
            if not user:
                user = User(email="test.lot.user@chimera.local", name="Lot Tester")
                db.session.add(user)
                db.session.commit()

        with client.session_transaction() as sess:
            sess["user_id"] = user.id
            sess["user_email"] = user.email

        with patch("providers.tcgplayer_lots.TCGplayerLotProvider.find_seller_lots") as mock_find:
            mock_find.return_value = {
                "success": True,
                "sellers": [],
                "total_sellers_found": 0,
                "scanned_cards_count": 10,
                "duration_seconds": 0.42,
            }

            resp = client.post(
                "/api/deals/tcgplayer-lots",
                json={
                    "mode": "lots",
                    "min_cards": 5,
                    "price_tolerance_mode": "decent_10",
                },
            )
            assert resp.status_code == 200
            data = resp.get_json()
            assert data["success"] is True
            assert data["total_sellers_found"] == 0
            assert mock_find.called

            # Verify multi-anchor parameters are forwarded
            resp2 = client.post(
                "/api/deals/tcgplayer-lots",
                json={
                    "mode": "anchor_card",
                    "min_cards": 3,
                    "anchor_card_ids": [1, 2],
                    "anchor_card_names": ["Sol Ring", "Rhystic Study"],
                    "anchor_match_mode": "any",
                },
            )
            assert resp2.status_code == 200
            kwargs = mock_find.call_args.kwargs
            assert kwargs["anchor_card_ids"] == [1, 2]
            assert kwargs["anchor_card_names"] == ["Sol Ring", "Rhystic Study"]
            assert kwargs["anchor_match_mode"] == "any"


def test_find_seller_lots_multi_anchor_all_and_any(lot_provider):
    watchlist = [
        DummyWatchlistItem(1, "Rhystic Study", target_price=40.00, market_price=38.00),
        DummyWatchlistItem(2, "Smothering Tithe", target_price=30.00, market_price=28.00),
        DummyWatchlistItem(3, "Sol Ring", target_price=2.00, market_price=1.80),
        DummyWatchlistItem(4, "Arcane Signet", target_price=1.50, market_price=1.00),
        DummyWatchlistItem(5, "Counterspell", target_price=1.50, market_price=1.20),
    ]

    # Seller A has BOTH anchors + 1 filler = 3 cards
    inv_seller_a = [
        {"productName": "Rhystic Study", "productId": 1, "marketPrice": 38.00, "listings": [{"sellerKey": "seller_a", "price": 37.00, "condition": "Near Mint"}]},
        {"productName": "Smothering Tithe", "productId": 2, "marketPrice": 28.00, "listings": [{"sellerKey": "seller_a", "price": 27.00, "condition": "Near Mint"}]},
        {"productName": "Sol Ring", "productId": 3, "marketPrice": 1.80, "listings": [{"sellerKey": "seller_a", "price": 1.70, "condition": "Near Mint"}]},
    ]
    # Seller B has ONLY Rhystic Study + 3 fillers = 4 cards (more total cards, only 1 anchor)
    inv_seller_b = [
        {"productName": "Rhystic Study", "productId": 1, "marketPrice": 38.00, "listings": [{"sellerKey": "seller_b", "price": 37.00, "condition": "Near Mint"}]},
        {"productName": "Sol Ring", "productId": 3, "marketPrice": 1.80, "listings": [{"sellerKey": "seller_b", "price": 1.70, "condition": "Near Mint"}]},
        {"productName": "Arcane Signet", "productId": 4, "marketPrice": 1.00, "listings": [{"sellerKey": "seller_b", "price": 0.90, "condition": "Near Mint"}]},
        {"productName": "Counterspell", "productId": 5, "marketPrice": 1.20, "listings": [{"sellerKey": "seller_b", "price": 1.10, "condition": "Near Mint"}]},
    ]

    def fake_discover_for_anchor(anchor_card_name, **kwargs):
        if "Rhystic" in anchor_card_name:
            return [
                {"sellerKey": "seller_a", "sellerName": "Shop Both"},
                {"sellerKey": "seller_b", "sellerName": "Shop One"},
            ]
        return [{"sellerKey": "seller_a", "sellerName": "Shop Both"}]

    def fake_inv(seller_key, all_names, english_only=True):
        return inv_seller_a if seller_key == "seller_a" else inv_seller_b

    with patch.object(lot_provider, "_discover_sellers_for_anchor", side_effect=fake_discover_for_anchor), \
         patch.object(lot_provider, "_query_seller_watchlist_inventory", side_effect=fake_inv):

        # Mode "all": only seller_a qualifies
        res_all = lot_provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="anchor_card",
            anchor_card_ids=[1, 2],
            anchor_match_mode="all",
            min_cards=3,
        )
        assert res_all["success"] is True
        assert res_all["total_sellers_found"] == 1
        assert res_all["sellers"][0]["sellerKey"] == "seller_a"
        assert res_all["sellers"][0]["matchedAnchorCount"] == 2
        assert res_all["sellers"][0]["totalAnchorCount"] == 2
        assert res_all["sellers"][0]["cards"][0]["isAnchor"] is True

        # Mode "any": both qualify, and seller_a (2 anchors) ranks ahead of seller_b (1 anchor)
        res_any = lot_provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="anchor_card",
            anchor_card_ids=[1, 2],
            anchor_match_mode="any",
            min_cards=3,
        )
        assert res_any["success"] is True
        assert res_any["total_sellers_found"] == 2
        assert res_any["sellers"][0]["sellerKey"] == "seller_a"
        assert res_any["sellers"][1]["sellerKey"] == "seller_b"
        assert res_any["sellers"][1]["matchedAnchorCount"] == 1


def test_find_seller_lots_returns_all_above_tolerance_cards(lot_provider):
    """Verifies aboveToleranceCards is no longer truncated to 10 items."""
    watchlist = [
        DummyWatchlistItem(i, f"Card {i}", target_price=1.00, market_price=1.00)
        for i in range(1, 21)
    ]

    # 5 qualifying cards ($0.90) + 15 above-tolerance cards ($5.00)
    mock_inventory = []
    for i in range(1, 6):
        mock_inventory.append({
            "productName": f"Card {i}",
            "productId": i,
            "marketPrice": 1.00,
            "listings": [{"sellerKey": "seller_full", "price": 0.90, "condition": "Near Mint"}],
        })
    for i in range(6, 21):
        mock_inventory.append({
            "productName": f"Card {i}",
            "productId": i,
            "marketPrice": 1.00,
            "listings": [{"sellerKey": "seller_full", "price": 5.00, "condition": "Near Mint"}],
        })

    with patch.object(lot_provider, "_discover_sellers_for_watchlist") as mock_disc, \
         patch.object(lot_provider, "_query_seller_watchlist_inventory") as mock_inv:
        mock_disc.return_value = [{"sellerKey": "seller_full", "sellerName": "Full List Shop"}]
        mock_inv.return_value = mock_inventory

        res = lot_provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="lots",
            min_cards=5,
            price_tolerance_mode="decent_10",
        )
        assert res["success"] is True
        assert res["total_sellers_found"] == 1
        seller = res["sellers"][0]
        assert seller["aboveToleranceCount"] == 15
        assert len(seller["aboveToleranceCards"]) == 15


def test_borderless_showcase_and_dain_anchor_and_lot_matching(lot_provider):
    """
    Verifies that accented watchlist items ('Dáin's Company', 'Dáin Ironfoot') and cards
    stocked only in '(Borderless)' or '(Showcase)' treatments are queried, paginated,
    and matched in both Anchor Card and Watchlist Lot modes.
    """
    watchlist = [
        DummyWatchlistItem(1, "Dáin's Company", target_price=2.00, market_price=1.30),
        DummyWatchlistItem(2, "Dáin Ironfoot", target_price=1.00, market_price=0.65),
        DummyWatchlistItem(3, "Dress Down", target_price=1.50, market_price=0.85),
    ]

    captured_product_terms = []
    seen_offsets = []

    def fake_post(url, payload, timeout=12.0):
        if "/listings" in url:
            return {"results": [{"results": []}]}
        term = payload.get("filters", {}).get("term", {})
        p_names = term.get("productName", [])
        captured_product_terms.extend(p_names)
        lterm = payload.get("listingSearch", {}).get("filters", {}).get("term", {})

        # Seller-specific paginated inventory query
        if lterm.get("sellerKey") == ["hobbit_shop"]:
            offset = payload.get("from", 0)
            seen_offsets.append(offset)
            if offset == 0:
                page_rows = [
                    {
                        "productName": "Dain's Company (Borderless)",
                        "setName": "The Hobbit",
                        "productId": 708775,
                        "marketPrice": 1.31,
                        "listings": [{"sellerKey": "hobbit_shop", "price": 1.15, "condition": "Near Mint"}],
                    }
                ] + [
                    {"productName": f"Filler {i}", "productId": 9000 + i, "marketPrice": 0.5, "listings": []}
                    for i in range(49)
                ]
                return {"results": [{"totalResults": 52, "results": page_rows}]}
            return {
                "results": [
                    {
                        "totalResults": 52,
                        "results": [
                            {
                                "productName": "Dain Ironfoot (Extended Art)",
                                "setName": "The Hobbit",
                                "productId": 708764,
                                "marketPrice": 0.65,
                                "listings": [{"sellerKey": "hobbit_shop", "price": 0.60, "condition": "Near Mint"}],
                            },
                            {
                                "productName": "Dress Down (Showcase)",
                                "setName": "Modern Horizons 2",
                                "productId": 239827,
                                "marketPrice": 0.85,
                                "listings": [{"sellerKey": "hobbit_shop", "price": 0.75, "condition": "Near Mint"}],
                            },
                        ],
                    }
                ]
            }

        # Anchor discovery query
        return {
            "results": [
                {
                    "totalResults": 1,
                    "results": [
                        {
                            "productName": "Dain's Company (Borderless)",
                            "setName": "The Hobbit",
                            "productId": 708775,
                            "marketPrice": 1.31,
                            "listings": [
                                {
                                    "sellerKey": "hobbit_shop",
                                    "sellerName": "Erebor Singles",
                                    "price": 1.15,
                                    "condition": "Near Mint",
                                }
                            ],
                        }
                    ],
                }
            ]
        }

    with patch.object(lot_provider, "_post_json", side_effect=fake_post):
        res = lot_provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="anchor_card",
            anchor_card_ids=[1],
            min_cards=3,
            price_tolerance_mode="decent_10",
        )

    assert "Dain's Company" in captured_product_terms
    assert "Dain's Company (Borderless)" in captured_product_terms
    assert "Dress Down (Showcase)" in captured_product_terms
    assert seen_offsets == [0, 50]
    assert res["total_sellers_found"] == 1
    seller = res["sellers"][0]
    assert seller["qualifyingCount"] == 3
    assert seller["matchedAnchorCount"] == 1
    matched_names = {c["name"] for c in seller["cards"]}
    assert matched_names == {"Dáin's Company", "Dáin Ironfoot", "Dress Down"}
    assert "productName=Dain%27s+Company" in seller["multiCardSearchUrl"]
    assert "Borderless" not in seller["multiCardSearchUrl"]


def test_is_reskin_tcg_product():
    from providers.tcgplayer_lots import is_reskin_tcg_product

    assert is_reskin_tcg_product({
        "productName": "Khan, Engineered Evil - Sheoldred, the Apocalypse (Borderless)",
        "setName": "Star Trek: Stardates",
    }) is True
    assert is_reskin_tcg_product({
        "productName": "Sheoldred, the Apocalypse",
        "setName": "Star Trek: Stardates",
    }) is True
    assert is_reskin_tcg_product({
        "productName": "Sheoldred, the Apocalypse",
        "setName": "Dominaria United",
    }) is False
    assert is_reskin_tcg_product({
        "productName": "Sheoldred, the Apocalypse (Showcase)",
        "setName": "Dominaria United",
    }) is False
    assert is_reskin_tcg_product({
        "productName": "Jin-Gitaxias, Core Augur",
        "setName": "New Phyrexia",
    }) is False


def test_discover_sellers_for_anchor_ignores_reskin_and_stale_baseline(lot_provider):
    """
    Ensures Star Trek reskin products are filtered out and a stale reskin-poisoned
    anchor_market_price ($67.58) does not clamp regular DMU Sheoldred ($104.31) down.
    """
    def fake_post(url, payload, timeout=12.0):
        if "/listings" in url:
            if "706216" in url:
                return {"results": [{"results": [{"sellerKey": "reskin_seller", "sellerName": "Trek Cards", "price": 60.0, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"}]}]}
            return {"results": [{"results": [{"sellerKey": "dmu_seller", "sellerName": "DMU Singles", "price": 98.0, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"}]}]}

        return {
            "results": [
                {
                    "results": [
                        {
                            "productId": 706216,
                            "productName": "Khan, Engineered Evil - Sheoldred, the Apocalypse (Borderless)",
                            "setName": "Star Trek: Stardates",
                            "marketPrice": 67.97,
                            "listings": [],
                        },
                        {
                            "productId": 282800,
                            "productName": "Sheoldred, the Apocalypse",
                            "setName": "Dominaria United",
                            "marketPrice": 104.31,
                            "listings": [],
                        },
                    ]
                }
            ]
        }

    with patch.object(lot_provider, "_post_json", side_effect=fake_post):
        candidates = lot_provider._discover_sellers_for_anchor(
            anchor_card_name="Sheoldred, the Apocalypse",
            anchor_target_price=None,
            anchor_market_price=67.58,
            tolerance_mode="decent_10",
        )

    assert len(candidates) == 1
    assert candidates[0]["sellerKey"] == "dmu_seller"
    assert candidates[0]["anchorListing"]["productId"] == 282800
    assert candidates[0]["anchorListing"]["baseMarketPrice"] == 104.31


def test_scryfall_cheapest_price_excludes_reskins():
    from providers.scryfall import ScryfallProvider

    sf = ScryfallProvider()
    mock_prints = [
        {
            "id": "sds-1",
            "name": "Sheoldred, the Apocalypse",
            "flavor_name": "Khan, Engineered Evil",
            "set_code": "SDS",
            "set_name": "Stardates",
            "prices": {"usd": "67.58", "usd_foil": None, "usd_etched": None},
            "tcgplayer_url": "https://www.tcgplayer.com/product/706216",
        },
        {
            "id": "dmu-1",
            "name": "Sheoldred, the Apocalypse",
            "flavor_name": None,
            "set_code": "DMU",
            "set_name": "Dominaria United",
            "prices": {"usd": "104.50", "usd_foil": None, "usd_etched": None},
            "tcgplayer_url": "https://www.tcgplayer.com/product/282800",
        },
    ]

    with patch.object(sf, "search_card_prints", return_value=mock_prints):
        res = sf.get_cheapest_tcgplayer_price("Sheoldred, the Apocalypse", finish="nonfoil")
        assert res is not None
        assert res["price"] == 104.50
        assert "DMU" in res["condition"]

        # When exclude_reskins=False, reskin is allowed
        res_with_reskin = sf.get_cheapest_tcgplayer_price(
            "Sheoldred, the Apocalypse", finish="nonfoil", exclude_reskins=False
        )
        assert res_with_reskin is not None
        assert res_with_reskin["price"] == 67.58
        assert "SDS" in res_with_reskin["condition"]


def test_eddie_the_judge_specific_anchor_with_duplicate_any_version_bruvac():
    """
    Reproduces and verifies fix for:
    Watchlist has BOTH Bruvac (Any Version, id=380) and Bruvac [SLD #2181] (Eddie the Judge, id=439).
    Frontend passes anchor_card_ids=[439] and anchor_card_names=['Bruvac the Grandiloquent'].
    - Seller A stocks Eddie the Judge Normal (656722) -> qualifies when finish='any' or 'nonfoil'.
    - Seller B stocks Eddie the Judge Rainbow Foil (656723) -> qualifies when finish='any' or 'foil', rejected when 'nonfoil'.
    - Seller C stocks only regular JMP/RVR Bruvac -> MUST BE REJECTED!
    """
    mock_sf = MagicMock()
    mock_sf.get_card_by_id.return_value = {
        "id": "27611498-176f-435a-91ad-f97e8c5d26de",
        "name": "Bruvac the Grandiloquent",
        "flavor_name": "Eddie the Judge",
        "set": "sld",
        "collector_number": "2181",
        "tcgplayer_id": 656722,
        "tcgplayer_etched_id": None,
    }

    eddie_normal = {
        "productId": 656722.0,
        "productName": "Eddie the Judge - Bruvac the Grandiloquent",
        "setName": "Secret Lair Drop Series",
        "setCode": "SLD",
        "customAttributes": {"number": "2181"},
        "marketPrice": 52.27,
        "foilOnly": False,
        "listings": [
            {"sellerKey": "seller_a", "sellerName": "Eddie Normal Shop", "price": 49.00, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"}
        ],
    }
    eddie_foil = {
        "productId": 656723.0,
        "productName": "Eddie the Judge - Bruvac the Grandiloquent (Rainbow Foil)",
        "setName": "Secret Lair Drop Series",
        "setCode": "SLD",
        "customAttributes": {"number": "2181"},
        "marketPrice": 52.72,
        "foilOnly": True,
        "listings": [
            {"sellerKey": "seller_b", "sellerName": "Eddie Foil Shop", "price": 50.00, "condition": "Near Mint", "printing": "Foil", "language": "English", "languageAbbreviation": "EN"}
        ],
    }
    regular_jmp = {
        "productId": 216530.0,
        "productName": "Bruvac the Grandiloquent",
        "setName": "Jumpstart",
        "setCode": "JMP",
        "customAttributes": {"number": "10"},
        "marketPrice": 40.56,
        "foilOnly": False,
        "listings": [
            {"sellerKey": "seller_c", "sellerName": "Regular Bruvac Shop", "price": 39.00, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"}
        ],
    }
    regular_rvr = {
        "productId": 531010.0,
        "productName": "Bruvac the Grandiloquent",
        "setName": "Ravnica Remastered",
        "setCode": "RVR",
        "customAttributes": {"number": "35"},
        "marketPrice": 44.03,
        "foilOnly": False,
        "listings": [
            {"sellerKey": "seller_c", "sellerName": "Regular Bruvac Shop", "price": 42.00, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"}
        ],
    }
    filler_cards = [
        {"productId": 1001, "productName": "Sol Ring", "setName": "Commander", "marketPrice": 1.50, "listings": []},
        {"productId": 1002, "productName": "Arcane Signet", "setName": "Commander", "marketPrice": 1.00, "listings": []},
        {"productId": 1003, "productName": "Counterspell", "setName": "Dominaria", "marketPrice": 1.20, "listings": []},
        {"productId": 1004, "productName": "Brainstorm", "setName": "Ice Age", "marketPrice": 1.00, "listings": []},
    ]

    def build_seller_fillers(s_key):
        out = []
        for f in filler_cards:
            fc = dict(f)
            fc["listings"] = [{"sellerKey": s_key, "price": f["marketPrice"], "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"}]
            out.append(fc)
        return out

    def fake_post(url, payload, timeout=12.0):
        if "/product/656722/listings" in url:
            return {"results": [{"results": eddie_normal["listings"]}]}
        if "/product/656723/listings" in url:
            return {"results": [{"results": eddie_foil["listings"]}]}

        term = payload.get("filters", {}).get("term", {})
        lterm = payload.get("listingSearch", {}).get("filters", {}).get("term", {})
        seller_keys = lterm.get("sellerKey") or []

        # Sibling finish discovery query (?q=Eddie+the+Judge + setCode=['SLD'])
        if "Eddie" in url and term.get("setCode") == ["SLD"]:
            return {"results": [{"totalResults": 3, "results": [eddie_normal, eddie_foil, regular_rvr]}]}

        # Seller-specific inventory queries
        if seller_keys == ["seller_a"]:
            if "productId" in term:
                return {"results": [{"totalResults": 1, "results": [eddie_normal]}]}
            return {"results": [{"totalResults": 4, "results": build_seller_fillers("seller_a")}]}
        if seller_keys == ["seller_b"]:
            if "productId" in term:
                return {"results": [{"totalResults": 1, "results": [eddie_foil]}]}
            return {"results": [{"totalResults": 4, "results": build_seller_fillers("seller_b")}]}
        if seller_keys == ["seller_c"]:
            if "productId" in term:
                return {"results": [{"totalResults": 0, "results": []}]}
            return {"results": [{"totalResults": 6, "results": [regular_jmp, regular_rvr] + build_seller_fillers("seller_c")}]}

        # Anchor discovery query by productId
        if "productId" in term:
            pids = set(term["productId"])
            # Ensure productId and productName are never combined
            assert "productName" not in term
            res_prods = []
            if 656722 in pids:
                res_prods.append(eddie_normal)
            if 656723 in pids:
                res_prods.append(eddie_foil)
            return {"results": [{"totalResults": len(res_prods), "results": res_prods}]}

        return {"results": [{"totalResults": 0, "results": []}]}

    def run_for_finish(eddie_finish):
        provider = TCGplayerLotProvider(scryfall_provider=mock_sf)
        watchlist = [
            DummyWatchlistItem(380, "Bruvac the Grandiloquent", market_price=40.56, set_code=None, finish="any"),
            DummyWatchlistItem(
                439,
                "Bruvac the Grandiloquent",
                market_price=52.27,
                set_code="SLD",
                collector_number="2181",
                finish=eddie_finish,
                scryfall_id="27611498-176f-435a-91ad-f97e8c5d26de",
            ),
            DummyWatchlistItem(1, "Sol Ring", market_price=1.50),
            DummyWatchlistItem(2, "Arcane Signet", market_price=1.00),
            DummyWatchlistItem(3, "Counterspell", market_price=1.20),
            DummyWatchlistItem(4, "Brainstorm", market_price=1.00),
        ]
        with patch.object(provider, "_post_json", side_effect=fake_post):
            return provider.find_seller_lots(
                watchlist_items=watchlist,
                mode="anchor_card",
                anchor_card_ids=[439],
                anchor_card_names=["Bruvac the Grandiloquent"],
                min_cards=5,
                price_tolerance_mode="decent_10",
            )

    # finish='any': both Seller A (Normal) and Seller B (Rainbow Foil) qualify; Seller C (regular Bruvac) rejected
    res_any = run_for_finish("any")
    assert res_any["success"] is True
    assert {s["sellerKey"] for s in res_any["sellers"]} == {"seller_a", "seller_b"}
    for seller in res_any["sellers"]:
        anchors = [c for c in seller["cards"] if c["isAnchor"]]
        assert len(anchors) == 1
        assert anchors[0]["id"] == 439
        assert anchors[0]["isSpecificVersion"] is True
        assert anchors[0]["productId"] in (656722, 656723)
        assert "Eddie the Judge" in anchors[0]["productName"]

    # finish='foil': only Seller B qualifies
    res_foil = run_for_finish("foil")
    assert {s["sellerKey"] for s in res_foil["sellers"]} == {"seller_b"}
    assert res_foil["sellers"][0]["cards"][0]["productId"] == 656723

    # finish='nonfoil': only Seller A qualifies
    res_nonfoil = run_for_finish("nonfoil")
    assert {s["sellerKey"] for s in res_nonfoil["sellers"]} == {"seller_a"}
    assert res_nonfoil["sellers"][0]["cards"][0]["productId"] == 656722


def test_specific_non_reskin_printing_and_multiple_printings_of_same_card():
    """
    Watchlist has Sheoldred [DMU #290] (Showcase, 282740) and Sheoldred [DMU #107] (Regular, 282800).
    Searching with anchor DMU #290 must NOT match a seller with only DMU #107, and must match a seller with DMU #290.
    """
    mock_sf = MagicMock()
    sf_by_id = {
        "fc5be7df-16e0-494c-b960-19fd64d57b35": {
            "id": "fc5be7df-16e0-494c-b960-19fd64d57b35",
            "name": "Sheoldred, the Apocalypse",
            "flavor_name": None,
            "set": "dmu",
            "collector_number": "290",
            "tcgplayer_id": 282740,
            "tcgplayer_etched_id": None,
        },
        "d67be074-cdd4-41d9-ac89-0a0456c4e4b2": {
            "id": "d67be074-cdd4-41d9-ac89-0a0456c4e4b2",
            "name": "Sheoldred, the Apocalypse",
            "flavor_name": None,
            "set": "dmu",
            "collector_number": "107",
            "tcgplayer_id": 282800,
            "tcgplayer_etched_id": None,
        },
    }
    mock_sf.get_card_by_id.side_effect = lambda sid: sf_by_id.get(sid)

    provider = TCGplayerLotProvider(scryfall_provider=mock_sf)
    watchlist = [
        DummyWatchlistItem(420, "Sheoldred, the Apocalypse", market_price=106.09, set_code="DMU", collector_number="290", finish="any", scryfall_id="fc5be7df-16e0-494c-b960-19fd64d57b35"),
        DummyWatchlistItem(421, "Sheoldred, the Apocalypse", market_price=106.30, set_code="DMU", collector_number="107", finish="any", scryfall_id="d67be074-cdd4-41d9-ac89-0a0456c4e4b2"),
        DummyWatchlistItem(1, "Sol Ring", market_price=1.50),
        DummyWatchlistItem(2, "Arcane Signet", market_price=1.00),
        DummyWatchlistItem(3, "Counterspell", market_price=1.20),
    ]

    dmu_290 = {
        "productId": 282740,
        "productName": "Sheoldred, the Apocalypse (Showcase)",
        "setName": "Dominaria United",
        "setCode": "DMU",
        "customAttributes": {"number": "290"},
        "marketPrice": 106.09,
        "listings": [{"sellerKey": "showcase_shop", "sellerName": "Showcase Shop", "price": 100.00, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"}],
    }
    dmu_107 = {
        "productId": 282800,
        "productName": "Sheoldred, the Apocalypse",
        "setName": "Dominaria United",
        "setCode": "DMU",
        "customAttributes": {"number": "107"},
        "marketPrice": 106.30,
        "listings": [{"sellerKey": "reg_shop", "sellerName": "Regular Shop", "price": 99.00, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"}],
    }

    def seller_fillers(s_key):
        return [
            {"productId": 1001, "productName": "Sol Ring", "marketPrice": 1.50, "listings": [{"sellerKey": s_key, "price": 1.40, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"}]},
            {"productId": 1002, "productName": "Arcane Signet", "marketPrice": 1.00, "listings": [{"sellerKey": s_key, "price": 0.90, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"}]},
            {"productId": 1003, "productName": "Counterspell", "marketPrice": 1.20, "listings": [{"sellerKey": s_key, "price": 1.10, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"}]},
        ]

    def fake_post(url, payload, timeout=12.0):
        if "/product/282740/listings" in url:
            return {"results": [{"results": dmu_290["listings"]}]}
        if "/product/282800/listings" in url:
            return {"results": [{"results": dmu_107["listings"]}]}

        term = payload.get("filters", {}).get("term", {})
        lterm = payload.get("listingSearch", {}).get("filters", {}).get("term", {})
        skeys = lterm.get("sellerKey") or []

        if skeys == ["showcase_shop"]:
            if "productId" in term:
                return {"results": [{"totalResults": 1, "results": [dmu_290]}]}
            return {"results": [{"totalResults": 3, "results": seller_fillers("showcase_shop")}]}
        if skeys == ["reg_shop"]:
            if "productId" in term:
                return {"results": [{"totalResults": 1, "results": [dmu_107]}]}
            return {"results": [{"totalResults": 3, "results": seller_fillers("reg_shop")}]}

        if "productId" in term:
            return {"results": [{"totalResults": 1, "results": [dmu_290]}]}
        return {"results": [{"totalResults": 0, "results": []}]}

    with patch.object(provider, "_post_json", side_effect=fake_post):
        res = provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="anchor_card",
            anchor_card_ids=[420],
            anchor_card_names=["Sheoldred, the Apocalypse"],
            min_cards=4,
        )

    assert res["success"] is True
    assert res["total_sellers_found"] == 1
    assert res["sellers"][0]["sellerKey"] == "showcase_shop"
    anchor_card = [c for c in res["sellers"][0]["cards"] if c["isAnchor"]][0]
    assert anchor_card["id"] == 420
    assert anchor_card["productId"] == 282740
    assert anchor_card["collectorNumber"] == "290"


def test_specific_version_finish_and_collector_number_filtering():
    """
    Shinka, the Bloodsoaked Keep [LTC #374] (Helm's Deep, finish='foil', tcgplayer_id=499325):
    - Seller with Normal printing of 499325 is rejected.
    - Seller with LTC #404 Surge Foil (499394) is rejected.
    - Seller with Foil printing of 499325 qualifies.
    """
    mock_sf = MagicMock()
    mock_sf.get_card_by_id.return_value = {
        "id": "f6cd3fbc-908d-4653-a133-e35843a5ac65",
        "name": "Shinka, the Bloodsoaked Keep",
        "flavor_name": "Helm's Deep",
        "set": "ltc",
        "collector_number": "374",
        "tcgplayer_id": 499325,
        "tcgplayer_etched_id": None,
    }
    provider = TCGplayerLotProvider(scryfall_provider=mock_sf)
    watchlist = [
        DummyWatchlistItem(133, "Shinka, the Bloodsoaked Keep", market_price=28.34, set_code="LTC", collector_number="374", finish="foil", scryfall_id="f6cd3fbc-908d-4653-a133-e35843a5ac65"),
        DummyWatchlistItem(1, "Sol Ring", market_price=1.50),
        DummyWatchlistItem(2, "Arcane Signet", market_price=1.00),
        DummyWatchlistItem(3, "Counterspell", market_price=1.20),
    ]

    shinka_374_normal_and_foil = {
        "productId": 499325,
        "productName": "Helm's Deep - Shinka, the Bloodsoaked Keep (Borderless)",
        "setName": "Commander: The Lord of the Rings: Tales of Middle-earth",
        "setCode": "LTC",
        "customAttributes": {"number": "374"},
        "marketPrice": 28.34,
        "listings": [
            {"sellerKey": "normal_only", "sellerName": "Normal Only", "price": 25.00, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"},
            {"sellerKey": "foil_shop", "sellerName": "Foil Shop", "price": 29.00, "condition": "Near Mint", "printing": "Foil", "language": "English", "languageAbbreviation": "EN"},
        ],
    }
    shinka_404_surge = {
        "productId": 499394,
        "productName": "Helm's Deep - Shinka, the Bloodsoaked Keep (Borderless) (Surge Foil)",
        "setName": "Commander: The Lord of the Rings: Tales of Middle-earth",
        "setCode": "LTC",
        "customAttributes": {"number": "404"},
        "marketPrice": 80.00,
        "foilOnly": True,
        "listings": [
            {"sellerKey": "surge_shop", "sellerName": "Surge 404 Shop", "price": 75.00, "condition": "Near Mint", "printing": "Foil", "language": "English", "languageAbbreviation": "EN"},
        ],
    }

    def seller_fillers(s_key):
        return [
            {"productId": 1001, "productName": "Sol Ring", "marketPrice": 1.50, "listings": [{"sellerKey": s_key, "price": 1.40, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"}]},
            {"productId": 1002, "productName": "Arcane Signet", "marketPrice": 1.00, "listings": [{"sellerKey": s_key, "price": 0.90, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"}]},
            {"productId": 1003, "productName": "Counterspell", "marketPrice": 1.20, "listings": [{"sellerKey": s_key, "price": 1.10, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"}]},
        ]

    def fake_post(url, payload, timeout=12.0):
        if "/product/499325/listings" in url:
            return {"results": [{"results": shinka_374_normal_and_foil["listings"]}]}
        if "/product/499394/listings" in url:
            return {"results": [{"results": shinka_404_surge["listings"]}]}

        term = payload.get("filters", {}).get("term", {})
        lterm = payload.get("listingSearch", {}).get("filters", {}).get("term", {})
        skeys = lterm.get("sellerKey") or []

        if "Helm" in url and term.get("setCode") == ["LTC"]:
            return {"results": [{"totalResults": 2, "results": [shinka_374_normal_and_foil, shinka_404_surge]}]}

        if skeys == ["foil_shop"]:
            if "productId" in term:
                return {"results": [{"totalResults": 1, "results": [shinka_374_normal_and_foil]}]}
            return {"results": [{"totalResults": 3, "results": seller_fillers("foil_shop")}]}
        if skeys == ["normal_only"]:
            if "productId" in term:
                return {"results": [{"totalResults": 1, "results": [shinka_374_normal_and_foil]}]}
            return {"results": [{"totalResults": 3, "results": seller_fillers("normal_only")}]}
        if skeys == ["surge_shop"]:
            if "productId" in term:
                return {"results": [{"totalResults": 1, "results": [shinka_404_surge]}]}
            return {"results": [{"totalResults": 3, "results": seller_fillers("surge_shop")}]}

        if "productId" in term:
            return {"results": [{"totalResults": 1, "results": [shinka_374_normal_and_foil]}]}
        return {"results": [{"totalResults": 0, "results": []}]}

    with patch.object(provider, "_post_json", side_effect=fake_post):
        res = provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="anchor_card",
            anchor_card_ids=[133],
            min_cards=4,
        )

    assert res["success"] is True
    assert {s["sellerKey"] for s in res["sellers"]} == {"foil_shop"}
    shinka = [c for c in res["sellers"][0]["cards"] if c["isAnchor"]][0]
    assert shinka["productId"] == 499325
    assert shinka["printing"] == "Foil"
    assert shinka["collectorNumber"] == "374"


def test_specific_version_in_lots_mode_queries_product_ids_and_preserves_any_version_reskin_filter():
    """
    In regular 'lots' mode (no anchor), specific-version items query by productId and match
    their exact reskin printing (Eddie the Judge 656722), while any-version items (Sheoldred)
    still exclude Star Trek reskins (706216) and match regular DMU printings (282800).
    """
    mock_sf = MagicMock()
    mock_sf.get_card_by_id.return_value = {
        "id": "27611498-176f-435a-91ad-f97e8c5d26de",
        "name": "Bruvac the Grandiloquent",
        "flavor_name": "Eddie the Judge",
        "set": "sld",
        "collector_number": "2181",
        "tcgplayer_id": 656722,
        "tcgplayer_etched_id": None,
    }
    provider = TCGplayerLotProvider(scryfall_provider=mock_sf)
    watchlist = [
        DummyWatchlistItem(439, "Bruvac the Grandiloquent", market_price=52.27, set_code="SLD", collector_number="2181", finish="any", scryfall_id="27611498-176f-435a-91ad-f97e8c5d26de"),
        DummyWatchlistItem(10, "Sheoldred, the Apocalypse", market_price=104.31, set_code="ANY"),
        DummyWatchlistItem(1, "Sol Ring", market_price=1.50),
        DummyWatchlistItem(2, "Arcane Signet", market_price=1.00),
        DummyWatchlistItem(3, "Counterspell", market_price=1.20),
    ]

    eddie_prod = {
        "productId": 656722,
        "productName": "Eddie the Judge - Bruvac the Grandiloquent",
        "setName": "Secret Lair Drop Series",
        "setCode": "SLD",
        "customAttributes": {"number": "2181"},
        "marketPrice": 52.27,
        "listings": [{"sellerKey": "lot_shop", "sellerName": "Lot Shop", "price": 50.00, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"}],
    }
    sheoldred_reskin = {
        "productId": 706216,
        "productName": "Khan, Engineered Evil - Sheoldred, the Apocalypse (Borderless)",
        "setName": "Star Trek: Stardates",
        "setCode": "SDS",
        "marketPrice": 67.97,
        "listings": [{"sellerKey": "lot_shop", "sellerName": "Lot Shop", "price": 60.00, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"}],
    }
    sheoldred_dmu = {
        "productId": 282800,
        "productName": "Sheoldred, the Apocalypse",
        "setName": "Dominaria United",
        "setCode": "DMU",
        "marketPrice": 104.31,
        "listings": [{"sellerKey": "lot_shop", "sellerName": "Lot Shop", "price": 99.00, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"}],
    }
    fillers = [
        {"productId": 1001, "productName": "Sol Ring", "marketPrice": 1.50, "listings": [{"sellerKey": "lot_shop", "sellerName": "Lot Shop", "price": 1.40, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"}]},
        {"productId": 1002, "productName": "Arcane Signet", "marketPrice": 1.00, "listings": [{"sellerKey": "lot_shop", "sellerName": "Lot Shop", "price": 0.90, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"}]},
        {"productId": 1003, "productName": "Counterspell", "marketPrice": 1.20, "listings": [{"sellerKey": "lot_shop", "sellerName": "Lot Shop", "price": 1.10, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"}]},
    ]

    seen_pid_queries = []

    def fake_post(url, payload, timeout=12.0):
        term = payload.get("filters", {}).get("term", {})
        lterm = payload.get("listingSearch", {}).get("filters", {}).get("term", {})
        skeys = lterm.get("sellerKey") or []

        if "Eddie" in url and term.get("setCode") == ["SLD"]:
            return {"results": [{"totalResults": 1, "results": [eddie_prod]}]}

        if "productId" in term:
            seen_pid_queries.append((tuple(term["productId"]), tuple(skeys)))
            return {"results": [{"totalResults": 1, "results": [eddie_prod]}]}

        if skeys == ["lot_shop"]:
            return {"results": [{"totalResults": 5, "results": [sheoldred_reskin, sheoldred_dmu] + fillers}]}

        return {"results": [{"totalResults": 3, "results": fillers}]}

    with patch.object(provider, "_post_json", side_effect=fake_post):
        res = provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="lots",
            min_cards=5,
        )

    assert res["success"] is True
    assert res["total_sellers_found"] == 1
    assert any(pids == (656722,) and sk == ("lot_shop",) for pids, sk in seen_pid_queries)
    cards_by_id = {c["id"]: c for c in res["sellers"][0]["cards"]}
    assert set(cards_by_id.keys()) == {439, 10, 1, 2, 3}
    assert cards_by_id[439]["productId"] == 656722
    assert cards_by_id[10]["productId"] == 282800


def test_above_threshold_metadata_sorting_and_near_miss_sellers(lot_provider):
    """
    Verifies:
    1. Above-threshold cards include thresholdPrice, overThresholdAmt, overThresholdPct
       and are sorted closest-to-threshold first.
    2. Stores that stock >= min_cards watchlist cards across qualifying + above-threshold
       (falling short of min_cards at strict threshold) are returned in near_miss_sellers
       without polluting qualifying sellers / total_sellers_found.
    """
    watchlist = [
        DummyWatchlistItem(1, "Card A", target_price=2.00, market_price=2.00),
        DummyWatchlistItem(2, "Card B", target_price=5.00, market_price=5.00),
        DummyWatchlistItem(3, "Card C", target_price=10.00, market_price=10.00),
        DummyWatchlistItem(4, "Card D", target_price=4.00, market_price=4.00),
        DummyWatchlistItem(5, "Card E", target_price=8.00, market_price=8.00),
    ]

    # Near-miss seller: 3 cards at threshold + 2 cards over threshold (Card D is +50%, Card E is +10% over $8.00 market_0 limit)
    near_miss_inv = [
        {"productName": "Card A", "productId": 1, "marketPrice": 2.00, "listings": [{"sellerKey": "near_shop", "price": 1.90, "condition": "Near Mint"}]},
        {"productName": "Card B", "productId": 2, "marketPrice": 5.00, "listings": [{"sellerKey": "near_shop", "price": 4.80, "condition": "Near Mint"}]},
        {"productName": "Card C", "productId": 3, "marketPrice": 10.00, "listings": [{"sellerKey": "near_shop", "price": 9.50, "condition": "Near Mint"}]},
        {"productName": "Card D", "productId": 4, "marketPrice": 4.00, "listings": [{"sellerKey": "near_shop", "price": 6.00, "condition": "Near Mint"}]},
        {"productName": "Card E", "productId": 5, "marketPrice": 8.00, "listings": [{"sellerKey": "near_shop", "price": 8.80, "condition": "Near Mint"}]},
    ]

    with patch.object(lot_provider, "_discover_sellers_for_watchlist") as mock_disc, \
         patch.object(lot_provider, "_query_seller_watchlist_inventory") as mock_inv:
        mock_disc.return_value = [{"sellerKey": "near_shop", "sellerName": "Almost There Games"}]
        mock_inv.return_value = near_miss_inv

        res = lot_provider.find_seller_lots(
            watchlist_items=watchlist,
            mode="lots",
            min_cards=5,
            price_tolerance_mode="market_0",
        )

    assert res["success"] is True
    assert res["total_sellers_found"] == 0
    assert res["sellers"] == []
    assert res["total_near_miss_found"] == 1
    assert len(res["near_miss_sellers"]) == 1

    nm = res["near_miss_sellers"][0]
    assert nm["sellerKey"] == "near_shop"
    assert nm["isNearMiss"] is True
    assert nm["qualifyingCount"] == 3
    assert nm["aboveToleranceCount"] == 2
    assert nm["totalWatchlistMatchedCount"] == 5
    assert nm["aboveToleranceSubtotal"] == 14.80

    # Closest-to-threshold first: Card E (+10.0% / +$0.80) before Card D (+50.0% / +$2.00)
    above = nm["aboveToleranceCards"]
    assert [c["name"] for c in above] == ["Card E", "Card D"]
    assert above[0]["thresholdPrice"] == 8.00
    assert above[0]["overThresholdAmt"] == 0.80
    assert above[0]["overThresholdPct"] == 10.0
    assert above[1]["thresholdPrice"] == 4.00
    assert above[1]["overThresholdAmt"] == 2.00
    assert above[1]["overThresholdPct"] == 50.0


def test_lot_finder_ui_above_threshold_controls():
    with open("templates/deals.html", "r", encoding="utf-8") as fh:
        deals_html = fh.read()
    assert 'id="kpi-lot-above-count"' in deals_html
    assert 'id="lot-results-toolbar"' in deals_html

    with open("static/js/deals_scanners.js", "r", encoding="utf-8") as fh:
        js = fh.read()
    assert "setLotGlobalViewMode" in js
    assert "setLotSellerViewTab" in js
    assert "toggleLotAboveCardSelection" in js
    assert "setLotAboveSortMode" in js



