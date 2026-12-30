"""Automated test suite for the Watchlist Tag Buyout Optimizer."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app import create_app
from chimera_mcp import execute_mcp_tool
from models import AllowedEmail, User, VendorPrice, WatchlistItem, db
from providers.tcgplayer_lots import TCGplayerLotProvider
from tag_buyout_optimizer import Offer, TagBuyoutOptimizer, VendorProfile


def _make_vp(vendor_name: str, price: float, in_stock: bool = True, condition: str = "NM"):
    return SimpleNamespace(
        vendor_name=vendor_name,
        price=price,
        in_stock=in_stock,
        condition=condition,
        product_url=f"https://example.com/{vendor_name.lower().replace(' ', '')}",
        search_url=f"https://example.com/search",
        last_checked=datetime.now(timezone.utc),
    )


def _make_item(
    item_id: int,
    name: str,
    *,
    tag: str = "Eldrazi",
    market_price: float = 5.0,
    vendor_prices: list | None = None,
    is_sealed: bool = False,
    in_binder: bool = False,
    set_code: str = "ANY",
    collector_number: str | None = None,
    finish: str = "nonfoil",
    is_active: bool = True,
):
    vps = vendor_prices or []

    def _get_vp(vname: str):
        for vp in vps:
            if vp.vendor_name.lower() == vname.lower():
                return vp
        return None

    return SimpleNamespace(
        id=item_id,
        name=name,
        tag=tag,
        market_price=market_price,
        lowest_in_stock_price=min((v.price for v in vps if v.in_stock and v.price > 0), default=market_price),
        target_price=None,
        vendor_prices=vps,
        get_vendor_price=_get_vp,
        is_sealed=is_sealed,
        in_binder=in_binder,
        binder_count=1 if in_binder else 0,
        set_code=set_code,
        collector_number=collector_number,
        finish=finish,
        scryfall_id=None,
        image_uri=f"https://cards.scryfall.io/{item_id}.jpg",
        is_active=is_active,
    )


def test_shipping_rules_and_mighty_meeple_pickup():
    ck = VendorProfile("dedicated:Card Kingdom", "Card Kingdom", "dedicated", 4.99, 50.00)
    assert ck.calc_shipping(49.99) == 4.99
    assert ck.calc_shipping(50.00) == 0.00

    scg = VendorProfile("dedicated:Star City Games", "Star City Games", "dedicated", 3.99, 75.00)
    assert scg.calc_shipping(74.99) == 3.99
    assert scg.calc_shipping(75.00) == 0.00

    csi = VendorProfile("dedicated:CoolStuffInc", "CoolStuffInc", "dedicated", 1.99, 150.00)
    assert csi.calc_shipping(149.99) == 1.99
    assert csi.calc_shipping(150.00) == 0.00

    mm_default = VendorProfile("dedicated:Mighty Meeple", "Mighty Meeple", "dedicated", 4.99, 50.00)
    assert mm_default.calc_shipping(10.00) == 4.99
    mm_pickup = VendorProfile("dedicated:Mighty Meeple", "Mighty Meeple", "dedicated", 0.00, 0.00)
    assert mm_pickup.calc_shipping(10.00) == 0.00

    tcg_seller = VendorProfile("tcg:abc12345", "Alpha Shop", "tcg_seller", 1.31, 0.0, tcg_free_threshold=5.00)
    assert tcg_seller.calc_shipping(4.99) == 1.31
    assert tcg_seller.calc_shipping(5.00) == 0.00

    tcg_high_ship = VendorProfile("tcg:def67890", "Heavy Ship", "tcg_seller", 3.99, 0.0, tcg_free_threshold=5.00)
    assert tcg_high_ship.calc_shipping(10.00) == 3.99

    direct = VendorProfile("tcg_direct", "TCGplayer Direct", "tcg_direct", 5.00, 50.00)
    assert direct.calc_shipping(49.99) == 5.00
    assert direct.calc_shipping(50.00) == 0.00


def test_threshold_unlock_shifts_card_to_save_shipping():
    opt = TagBuyoutOptimizer()
    # CK has card 0 ($49.00) and card 1 ($1.50).
    # Seller A has card 1 for $1.00 + $1.31 shipping (cheaper card price, but CK is at $49.00!).
    # Moving card 1 to CK costs +$0.50 on card 1, unlocks $50 free ship, saves $4.99 + $1.31 = $6.30 shipping!
    ck = VendorProfile(
        "dedicated:Card Kingdom",
        "Card Kingdom",
        "dedicated",
        4.99,
        50.00,
        offers={0: Offer(0, 49.00), 1: Offer(1, 1.50)},
        mask=0b11,
    )
    seller_a = VendorProfile(
        "tcg:aaaa1111",
        "Seller A",
        "tcg_seller",
        1.31,
        0.00,
        offers={1: Offer(1, 1.00)},
        mask=0b10,
    )
    solved = opt._solve_pool([ck, seller_a], 2)
    best = solved["best"]
    assert best is not None
    assert best["package_count"] == 1
    assert best["landed_total"] == 50.50
    assert best["assignment"] == {0: 0, 1: 0}


def test_single_dedicated_site_wins():
    items = [
        _make_item(1, "Sol Ring", market_price=2.0, vendor_prices=[_make_vp("Card Kingdom", 1.50)]),
        _make_item(2, "Mana Vault", market_price=55.0, vendor_prices=[_make_vp("Card Kingdom", 50.00)]),
    ]
    opt = TagBuyoutOptimizer()
    with patch.object(opt, "_gather_tcgplayer_offers", return_value=([], {"sellers_discovered": 0, "sellers_deep_checked": 0})):
        res = opt.optimize(items, "Eldrazi")

    assert res["success"] is True
    rec = res["recommended_plan"]
    assert rec["strategy_type"] == "single_dedicated"
    assert rec["package_count"] == 1
    assert rec["est_shipping"] == 0.0
    assert rec["landed_total"] == 51.50


def test_multi_seller_tcgplayer_wins_over_dedicated():
    items = [
        _make_item(1, "Card A", market_price=10.0, vendor_prices=[_make_vp("Card Kingdom", 14.00)]),
        _make_item(2, "Card B", market_price=10.0, vendor_prices=[_make_vp("Card Kingdom", 14.00)]),
    ]
    opt = TagBuyoutOptimizer()
    tcg_sellers = [
        VendorProfile(
            "tcg:s1",
            "Seller One",
            "tcg_seller",
            1.31,
            0.0,
            offers={0: Offer(0, 8.00), 1: Offer(1, 8.00)},
            mask=0b11,
        )
    ]
    with patch.object(opt, "_gather_tcgplayer_offers", return_value=(tcg_sellers, {"sellers_discovered": 1, "sellers_deep_checked": 1})):
        res = opt.optimize(items, "Eldrazi")

    rec = res["recommended_plan"]
    assert rec["strategy_type"] == "tcgplayer_single"
    assert rec["landed_total"] == 16.00  # >= $5 so free shipping


def test_hybrid_combo_wins_and_fewest_packages():
    # Card Kingdom has Card A ($10) and Card B ($10) cheaply, but is OOS on Card C ($10).
    # TCG Seller 1 has Card C ($9) + Card A ($15) + Card B ($15).
    # Hybrid (CK for A+B + Seller 1 for C) = $20 + $4.99 + $9.00 = $33.99 (2 pkgs)
    # Single-package Seller 1 = $15 + $15 + $9 = $39.00 (1 pkg) -> Fewest Packages!
    items = [
        _make_item(1, "Card A", market_price=10.0, vendor_prices=[_make_vp("Card Kingdom", 10.00)]),
        _make_item(2, "Card B", market_price=10.0, vendor_prices=[_make_vp("Card Kingdom", 10.00)]),
        _make_item(3, "Card C", market_price=10.0, vendor_prices=[]),
    ]
    opt = TagBuyoutOptimizer()
    tcg_sellers = [
        VendorProfile(
            "tcg:s1",
            "Full Stock Shop",
            "tcg_seller",
            1.31,
            0.0,
            offers={0: Offer(0, 15.00), 1: Offer(1, 15.00), 2: Offer(2, 9.00)},
            mask=0b111,
        )
    ]
    with patch.object(opt, "_gather_tcgplayer_offers", return_value=(tcg_sellers, {"sellers_discovered": 1, "sellers_deep_checked": 1})):
        res = opt.optimize(items, "Eldrazi")

    best = res["plans"]["best_overall"]
    fewest = res["plans"]["fewest_packages"]
    assert best["strategy_type"] == "hybrid_combo"
    assert best["package_count"] == 2
    assert best["landed_total"] == 33.99
    assert fewest["package_count"] == 1
    assert fewest["landed_total"] == 39.00
    assert fewest["extra_cost_vs_best"] == 5.01

    # Also verify Dedicated Site + TCG Fill on Card Kingdom
    ck_row = next(d for d in res["dedicated_sites"] if d["store_name"] == "Card Kingdom")
    assert ck_row["in_stock_count"] == 2
    assert ck_row["missing_count"] == 1
    assert ck_row["with_tcg_fill"]["landed_total"] == 33.99


def test_sealed_skipped_exclude_owned_and_uncovered():
    items = [
        _make_item(1, "Wanted Single", tag="Cube", market_price=5.0, vendor_prices=[]),
        _make_item(2, "Owned Single", tag="Cube", market_price=5.0, in_binder=True, vendor_prices=[_make_vp("Card Kingdom", 4.0)]),
        _make_item(3, "Booster Box", tag="Cube", market_price=120.0, is_sealed=True),
    ]
    opt = TagBuyoutOptimizer()
    with patch.object(opt, "_gather_tcgplayer_offers", return_value=([], {"sellers_discovered": 0, "sellers_deep_checked": 0})):
        res = opt.optimize(items, "Cube", exclude_owned=True)

    assert res["skipped_sealed_count"] == 1
    assert res["skipped_owned_count"] == 1
    assert res["total_cards_in_tag"] == 1
    assert res["coverable_count"] == 0
    assert len(res["uncovered_cards"]) == 1
    assert res["uncovered_cards"][0]["name"] == "Wanted Single"


def test_live_refresh_dedicated_mode_queries_providers():
    items = [_make_item(1, "Lightning Bolt", tag="Burn", market_price=1.5)]
    mock_de = MagicMock()
    mock_de.cardkingdom_singles.search_card.return_value = {
        "vendor_name": "Card Kingdom",
        "price": 1.25,
        "condition": "NM",
        "in_stock": True,
        "product_url": "https://www.cardkingdom.com/bolt",
    }
    mock_de.starcitygames.search_card.return_value = None
    mock_de.coolstuffinc.search_card.return_value = None
    mock_de.mightymeeple.search_card.return_value = None
    mock_de.getsomegame.search_card.return_value = None
    mock_de.twistoffategames.search_card.return_value = None
    mock_de.manapool.search_card.return_value = None

    persisted = []
    opt = TagBuyoutOptimizer(deal_engine=mock_de)
    with patch.object(opt, "_gather_tcgplayer_offers", return_value=([], {"sellers_discovered": 0, "sellers_deep_checked": 0})):
        res = opt.optimize(
            items,
            "Burn",
            live_refresh_dedicated=True,
            persist_vendor_callback=lambda it, vn, r: persisted.append((it.id, vn, r["price"])),
        )

    assert mock_de.cardkingdom_singles.search_card.called
    assert len(persisted) == 1
    assert persisted[0] == (1, "Card Kingdom", 1.25)
    assert res["telemetry"]["dedicated"]["mode"] == "live"
    assert res["recommended_plan"]["subtotal"] == 1.25


def test_tcgplayer_specific_version_and_reskin_exclusion():
    lot_provider = TCGplayerLotProvider()
    opt = TagBuyoutOptimizer(lot_provider=lot_provider)

    # Item 0: ANY version of Sheoldred, the Apocalypse -> must ignore reskin
    # Item 1: Specific version SLD #100 foil
    items = [
        _make_item(1, "Sheoldred, the Apocalypse", tag="Swamp", market_price=75.0, set_code="ANY"),
        _make_item(2, "Sol Ring", tag="Swamp", market_price=20.0, set_code="SLD", collector_number="100", finish="foil"),
    ]

    mock_search_resp = {
        "results": [
            {
                "results": [
                    {
                        "productId": 9991,
                        "productName": "Khan, Engineered Evil - Sheoldred, the Apocalypse (Borderless)",
                        "setName": "Star Trek: Stardates",
                        "setCode": "STT",
                        "marketPrice": 120.0,
                        "listings": [
                            {"sellerKey": "s_reskin", "sellerName": "Reskin Store", "price": 110.0, "shippingPrice": 0.0, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"}
                        ],
                    },
                    {
                        "productId": 9992,
                        "productName": "Sheoldred, the Apocalypse",
                        "setName": "Dominaria United",
                        "setCode": "DMU",
                        "marketPrice": 75.0,
                        "listings": [
                            {"sellerKey": "s_real", "sellerName": "Real Store", "price": 72.0, "shippingPrice": 0.0, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"}
                        ],
                    },
                    {
                        "productId": 9993,
                        "productName": "Sol Ring",
                        "setName": "Secret Lair Drop",
                        "setCode": "SLD",
                        "customAttributes": {"number": "100"},
                        "marketPrice": 20.0,
                        "listings": [
                            {"sellerKey": "s_real", "sellerName": "Real Store", "price": 25.0, "shippingPrice": 0.0, "condition": "Near Mint", "printing": "Normal", "language": "English", "languageAbbreviation": "EN"},
                            {"sellerKey": "s_real", "sellerName": "Real Store", "price": 19.0, "shippingPrice": 0.0, "condition": "Near Mint", "printing": "Foil", "language": "English", "languageAbbreviation": "EN"},
                        ],
                    },
                ]
            }
        ]
    }

    with patch.object(lot_provider, "_resolve_specific_version_specs", return_value={
        f"id:2": {
            "slot_key": "id:2",
            "is_specific": True,
            "set_code": "SLD",
            "raw_collector_number": "100",
            "collector_number": "100",
            "finish": "foil",
            "canonical_name": "Sol Ring",
            "canonical_key": "sol ring",
            "flavor_name": None,
            "flavor_key": "",
            "product_ids": {9993},
        }
    }):
        with patch.object(lot_provider, "_post_json", return_value=mock_search_resp):
            with patch.object(lot_provider, "_query_seller_watchlist_inventory", return_value=[]):
                vendors, _ = opt._gather_tcgplayer_offers(items, include_tcg_direct=False)

    seller_ids = {v.seller_key for v in vendors}
    assert "s_reskin" not in seller_ids
    assert "s_real" in seller_ids
    real_v = next(v for v in vendors if v.seller_key == "s_real")
    assert real_v.offers[0].price == 72.0
    assert real_v.offers[1].price == 19.0  # Foil matched, Normal ignored


@pytest.fixture
def flask_test_ctx():
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {},
        "DISCORD_WEBHOOK_URL": "",
        "ADMIN_EMAIL": "buyout_test@chimera.io",
    })
    with app.app_context():
        db.create_all()
        allowed = AllowedEmail.get_by_email("buyout_test@chimera.io")
        if not allowed:
            allowed = AllowedEmail(email="buyout_test@chimera.io", is_admin=True, notes="Test", added_by="Test")
            db.session.add(allowed)
        user = User.query.filter(db.func.lower(User.email) == "buyout_test@chimera.io").first()
        if not user:
            user = User(email="buyout_test@chimera.io", name="Buyout Tester", is_admin=True, is_active=True)
            db.session.add(user)
        db.session.flush()

        w1 = WatchlistItem(user_id=user.id, name="Rhystic Study", tag="Blue Staples", tcgplayer_market_price=40.0, is_active=True)
        w2 = WatchlistItem(user_id=user.id, name="Mystic Remora", tag="Blue Staples", tcgplayer_market_price=10.0, is_active=True)
        db.session.add_all([w1, w2])
        db.session.flush()

        db.session.add_all([
            VendorPrice(watchlist_id=w1.id, vendor_name="Card Kingdom", price=39.0, condition="NM", in_stock=True),
            VendorPrice(watchlist_id=w2.id, vendor_name="Card Kingdom", price=12.0, condition="NM", in_stock=True),
        ])
        db.session.commit()

        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = user.id
            sess["user_email"] = user.email
            sess["is_admin"] = True

        yield app, client, user


def test_flask_routes_and_mcp_tool(flask_test_ctx):
    app, client, user = flask_test_ctx

    # 1. Watchlist & Deals UI smoke checks
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert b"btn-buyout-selected-tag" in r_index.data

    r_deals = client.get("/deals")
    assert r_deals.status_code == 200
    assert b"btn-deals-sec-buyout" in r_deals.data
    assert b"deals-tag-buyout-container" in r_deals.data

    r_redir = client.get("/tag-buyout", follow_redirects=False)
    assert r_redir.status_code == 302
    assert "/deals#buyout" in r_redir.headers.get("Location", "")

    # 2. API endpoint POST /api/deals/tag-buyout
    with patch.object(app.tag_buyout_optimizer, "_gather_tcgplayer_offers", return_value=([], {"sellers_discovered": 0, "sellers_deep_checked": 0})):
        r_api = client.post(
            "/api/deals/tag-buyout",
            json={"tag": "Blue Staples", "include_tcgplayer": True},
        )
    assert r_api.status_code == 200
    data = r_api.get_json()
    assert data["success"] is True
    assert data["tag"] == "Blue Staples"
    assert data["total_cards_in_tag"] == 2
    assert data["recommended_plan"]["landed_total"] == 51.00
    assert data["recommended_plan"]["est_shipping"] == 0.0

    # Missing tag returns 400
    r_bad = client.post("/api/deals/tag-buyout", json={"tag": ""})
    assert r_bad.status_code == 400

    # 3. MCP tool execution
    with patch("tag_buyout_optimizer.TagBuyoutOptimizer._gather_tcgplayer_offers", return_value=([], {"sellers_discovered": 0, "sellers_deep_checked": 0})):
        mcp_res = execute_mcp_tool(user, "optimize_tag_buyout", {"tag": "Blue Staples"})
    assert not mcp_res.get("isError")
    import json as _json
    mcp_payload = _json.loads(mcp_res["content"][0]["text"])
    assert mcp_payload["success"] is True
    assert mcp_payload["recommended_plan"]["landed_total"] == 51.00


def test_uppercase_seller_key_preserved_in_stage_b():
    lot_provider = TCGplayerLotProvider()
    opt = TagBuyoutOptimizer(lot_provider=lot_provider)
    items = [_make_item(1, "Sol Ring", tag="Staples", market_price=2.0)]

    mock_search_resp = {
        "results": [
            {
                "results": [
                    {
                        "productId": 1001,
                        "productName": "Sol Ring",
                        "setName": "Commander",
                        "lowestPrice": 2.0,
                        "marketPrice": 2.0,
                        "listings": [
                            {
                                "sellerKey": "44FC0A70",
                                "sellerName": "Cardhaus Games",
                                "sellerSales": "50000+",
                                "price": 2.0,
                                "shippingPrice": 1.49,
                                "condition": "Near Mint",
                                "printing": "Normal",
                                "language": "English",
                                "languageAbbreviation": "EN",
                            }
                        ],
                    }
                ]
            }
        ]
    }
    captured_keys = []

    def _fake_deep_scan(seller_key, **kwargs):
        captured_keys.append(seller_key)
        return []

    with patch.object(lot_provider, "_post_json", return_value=mock_search_resp):
        with patch.object(lot_provider, "_query_seller_watchlist_inventory", side_effect=_fake_deep_scan):
            vendors, _ = opt._gather_tcgplayer_offers(items, include_tcg_direct=False)

    assert "44FC0A70" in captured_keys
    assert "44fc0a70" not in captured_keys
    assert vendors[0].seller_key == "44FC0A70"


def test_shipping_not_zeroed_by_above_threshold_or_missing_shipping():
    lot_provider = TCGplayerLotProvider()
    opt = TagBuyoutOptimizer(lot_provider=lot_provider)
    items = [
        _make_item(1, "Expensive Card", tag="Test", market_price=10.0),
        _make_item(2, "Cheap Card", tag="Test", market_price=1.0),
    ]

    mock_resp = {
        "results": [
            {
                "results": [
                    {
                        "productId": 101,
                        "productName": "Expensive Card",
                        "marketPrice": 10.0,
                        "listings": [
                            # Seller A: >=$5 shows 0.00 shipping, cheap card has None shipping -> must default 1.31
                            {"sellerKey": "s_none", "sellerName": "Seller None", "price": 10.0, "shippingPrice": 0.0, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"},
                            # Seller B: >=$5 shows 0.00 shipping, cheap card has 1.49 -> must be 1.49
                            {"sellerKey": "s_real", "sellerName": "Seller Real", "price": 10.0, "shippingPrice": 0.0, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"},
                        ],
                    },
                    {
                        "productId": 102,
                        "productName": "Cheap Card",
                        "marketPrice": 1.0,
                        "listings": [
                            {"sellerKey": "s_none", "sellerName": "Seller None", "price": 1.0, "shippingPrice": None, "sellerShippingPrice": None, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"},
                            {"sellerKey": "s_real", "sellerName": "Seller Real", "price": 1.0, "shippingPrice": 1.49, "condition": "Near Mint", "language": "English", "languageAbbreviation": "EN"},
                        ],
                    },
                ]
            }
        ]
    }

    with patch.object(lot_provider, "_post_json", return_value=mock_resp):
        with patch.object(lot_provider, "_query_seller_watchlist_inventory", return_value=[]):
            vendors, _ = opt._gather_tcgplayer_offers(items, include_tcg_direct=False)

    by_key = {v.seller_key: v for v in vendors}
    assert by_key["s_none"].base_shipping == 1.31
    assert by_key["s_real"].base_shipping == 1.49


def test_consolidation_mode_avoids_single_card_splits():
    items = [
        _make_item(1, "Card 1", tag="Deck", market_price=10.0),
        _make_item(2, "Card 2", tag="Deck", market_price=10.0),
        _make_item(3, "Card 3", tag="Deck", market_price=10.0),
    ]
    mega = VendorProfile(
        "tcg:mega",
        "Mega Consolidator",
        "tcg_seller",
        1.31,
        0.0,
        offers={0: Offer(0, 10.20), 1: Offer(1, 10.20), 2: Offer(2, 10.20)},
        mask=0b111,
    )
    single_sellers = [
        VendorProfile("tcg:u0", "OneCard 0", "tcg_seller", 1.31, 0.0, offers={0: Offer(0, 10.00)}, mask=0b001),
        VendorProfile("tcg:u1", "OneCard 1", "tcg_seller", 1.31, 0.0, offers={1: Offer(1, 10.00)}, mask=0b010),
        VendorProfile("tcg:u2", "OneCard 2", "tcg_seller", 1.31, 0.0, offers={2: Offer(2, 10.00)}, mask=0b100),
    ]
    opt = TagBuyoutOptimizer()
    with patch.object(opt, "_gather_tcgplayer_offers", return_value=([mega] + single_sellers, {"sellers_discovered": 4, "sellers_deep_checked": 1})):
        res_bal = opt.optimize(items, "Deck", include_dedicated_sites=False, consolidation_mode="balanced")
        res_chp = opt.optimize(items, "Deck", include_dedicated_sites=False, consolidation_mode="cheapest")

    # Balanced ($1.50/pkg penalty) keeps 1 package ($30.60) instead of 3 1-card sellers ($30.00)
    assert res_bal["recommended_plan"]["package_count"] == 1
    assert res_bal["recommended_plan"]["landed_total"] == 30.60
    assert res_bal["plans"]["cheapest_unconsolidated"]["package_count"] == 3
    assert res_bal["plans"]["cheapest_unconsolidated"]["landed_total"] == 30.00

    # Cheapest allows the 3-package $30.00 split, while fewest_packages still finds the 1-package mega seller
    assert res_chp["recommended_plan"]["package_count"] == 3
    assert res_chp["recommended_plan"]["landed_total"] == 30.00
    assert res_chp["plans"]["fewest_packages"]["package_count"] == 1
    assert res_chp["plans"]["fewest_packages"]["landed_total"] == 30.60


def test_min_set_cover_finds_true_fewest_packages():
    opt = TagBuyoutOptimizer()
    # 4 cards covered by 2 consolidators (0+1, 2+3), plus 4 cheaper 1-card sellers
    pool = [
        VendorProfile("tcg:c1", "Pair A", "tcg_seller", 1.31, 0.0, offers={0: Offer(0, 11.0), 1: Offer(1, 11.0)}, mask=0b0011),
        VendorProfile("tcg:c2", "Pair B", "tcg_seller", 1.31, 0.0, offers={2: Offer(2, 11.0), 3: Offer(3, 11.0)}, mask=0b1100),
        VendorProfile("tcg:s0", "Single 0", "tcg_seller", 1.31, 0.0, offers={0: Offer(0, 9.0)}, mask=0b0001),
        VendorProfile("tcg:s1", "Single 1", "tcg_seller", 1.31, 0.0, offers={1: Offer(1, 9.0)}, mask=0b0010),
        VendorProfile("tcg:s2", "Single 2", "tcg_seller", 1.31, 0.0, offers={2: Offer(2, 9.0)}, mask=0b0100),
        VendorProfile("tcg:s3", "Single 3", "tcg_seller", 1.31, 0.0, offers={3: Offer(3, 9.0)}, mask=0b1000),
    ]
    solved = opt._solve_pool(pool, 4, package_penalty=0.0)
    assert solved["fewest_packages"]["package_count"] == 2
    assert solved["fewest_packages"]["landed_total"] == 44.00
    assert solved["absolute_cheapest"]["package_count"] == 4
    assert solved["absolute_cheapest"]["landed_total"] == 36.00
