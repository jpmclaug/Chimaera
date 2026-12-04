import pytest
from unittest.mock import MagicMock, patch
from providers.tcgplayer_lots import TCGplayerLotProvider


class DummyWatchlistItem:
    def __init__(self, id, name, target_price=None, market_price=None, lowest_in_stock_price=None, tag=None, set_code="ANY"):
        self.id = id
        self.name = name
        self.target_price = target_price
        self.market_price = market_price
        self.lowest_in_stock_price = lowest_in_stock_price
        self.tag = tag
        self.set_code = set_code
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

