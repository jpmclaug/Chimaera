from unittest.mock import patch

import pytest

from app import create_app
from models import AllowedEmail, User, VendorPrice, WatchlistItem, db
from providers.tcgplayer_sealed import TCGplayerSealedProvider


@pytest.fixture
def seller_key_app():
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "WTF_CSRF_ENABLED": False,
        "SECRET_KEY": "test-secret-seller-keys",
        "ADMIN_EMAIL": "keys@example.com",
    })
    with app.app_context():
        db.create_all()
        if not AllowedEmail.query.filter(db.func.lower(AllowedEmail.email) == "keys@example.com").first():
            db.session.add(AllowedEmail(email="keys@example.com", is_admin=True))
        user = User.query.filter(db.func.lower(User.email) == "keys@example.com").first()
        if not user:
            user = User(email="keys@example.com", name="Keys Admin", is_admin=True, is_active=True)
            db.session.add(user)
            db.session.flush()
        uid = user.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user_id"] = uid
            sess["user_email"] = "keys@example.com"
            sess["is_admin"] = True
        yield client, app, uid


def test_vendor_price_tcg_seller_key_extraction():
    vp_query = VendorPrice(
        vendor_name="TCGplayer",
        price=99.99,
        product_url="https://www.tcgplayer.com/product/555111?seller=43d828c6&Language=English&page=1",
    )
    assert vp_query.tcg_seller_key == "43d828c6"
    assert vp_query.to_dict()["seller_key"] == "43d828c6"

    vp_feedback = VendorPrice(
        vendor_name="TCGplayer",
        price=45.0,
        product_url="https://shop.tcgplayer.com/sellerfeedback/a1b2c3d4",
    )
    assert vp_feedback.tcg_seller_key == "a1b2c3d4"

    vp_generic = VendorPrice(
        vendor_name="TCGplayer",
        price=12.0,
        product_url="https://www.tcgplayer.com/product/555111?Language=English",
    )
    assert vp_generic.tcg_seller_key is None
    assert vp_generic.to_dict()["seller_key"] is None

    vp_other_vendor = VendorPrice(
        vendor_name="Card Kingdom",
        price=12.0,
        product_url="https://www.cardkingdom.com/item?seller=43d828c6",
    )
    assert vp_other_vendor.tcg_seller_key is None


def test_sealed_scan_includes_best_seller_key_and_add_sealed_preserves_it(seller_key_app):
    client, app, uid = seller_key_app
    provider = TCGplayerSealedProvider()

    fake_listings = [
        {
            "listingId": 1001,
            "sellerKey": "9f8e7d6c",
            "sellerName": "Arcane Vault Games",
            "sellerRating": 99.9,
            "sellerSales": "5000+",
            "directSeller": False,
            "goldSeller": True,
            "verifiedSeller": True,
            "condition": "Unopened",
            "language": "English",
            "languageAbbreviation": "EN",
            "quantity": 3,
            "price": 120.0,
            "shippingPrice": 0.0,
            "landedPrice": 120.0,
            "buyUrl": "https://www.tcgplayer.com/product/777888?seller=9f8e7d6c&Language=English&page=1",
        }
    ]

    with patch.object(provider, "get_product_live_listings", return_value=fake_listings):
        scan = provider.scan_sealed_deals([
            {
                "productId": 777888,
                "productName": "Foundations Play Booster Display",
                "setName": "Foundations",
                "setCode": "FDN",
                "marketPrice": 140.0,
                "targetPrice": 125.0,
            }
        ])

    assert scan["success"] is True
    prod = scan["products"][0]
    assert prod["bestSellerKey"] == "9f8e7d6c"
    assert prod["listings"][0]["sellerKey"] == "9f8e7d6c"

    resp = client.post("/api/watchlist/add-sealed", json={"products": [prod], "tag": "Sealed"})
    assert resp.status_code == 201
    with app.app_context():
        item = WatchlistItem.query.filter_by(user_id=uid, tcgplayer_product_id=777888).first()
        assert item is not None
        tcg = item.get_vendor_price("TCGplayer")
        assert tcg is not None
        assert tcg.tcg_seller_key == "9f8e7d6c"


def test_templates_render_copyable_seller_key_badge_for_tcg_offers(seller_key_app):
    client, app, uid = seller_key_app
    with app.app_context():
        item = WatchlistItem(
            user_id=uid,
            name="Modern Horizons 3 Play Booster Box",
            set_code="MH3",
            collector_number="SEALED",
            finish="sealed",
            target_price=260.0,
            tcgplayer_product_id=541234,
            tcgplayer_market_price=280.0,
            tag="Sealed",
        )
        db.session.add(item)
        db.session.flush()
        db.session.add(VendorPrice(
            watchlist_id=item.id,
            vendor_name="TCGplayer",
            price=245.0,
            condition="Unopened",
            in_stock=True,
            product_url="https://www.tcgplayer.com/product/541234?seller=43d828c6&Language=English&page=1",
        ))
        db.session.commit()

    for route in ("/", "/deals", "/admin"):
        res = client.get(route)
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        assert 'data-seller-key="43d828c6"' in html, f"Expected seller key badge on {route}"
        assert "copyTcgSellerKeyFromEl(this, event)" in html, f"Expected copy handler on {route}"


def test_js_and_css_wire_copyable_seller_keys_across_all_tcg_views():
    with open("static/js/app.js", "r", encoding="utf-8") as fh:
        app_js = fh.read()
    assert "function copyTcgSellerKey(" in app_js
    assert "function copyTcgSellerKeyFromEl(" in app_js
    assert "function renderTcgSellerKeyBadge(" in app_js
    assert "renderTcgSellerKeyBadge(vp.seller_key" in app_js
    assert "renderTcgSellerKeyBadge(best.seller_key" in app_js

    with open("static/js/deals_scanners.js", "r", encoding="utf-8") as fh:
        deals_js = fh.read()
    assert "renderTcgSellerKeyBadge(seller.sellerKey, seller.sellerName)" in deals_js
    assert "renderTcgSellerKeyBadge(s.sellerKey, s.sellerName" in deals_js
    assert "renderTcgSellerKeyBadge(l.sellerKey, l.sellerName" in deals_js

    with open("static/js/seller_scout.js", "r", encoding="utf-8") as fh:
        scout_js = fh.read()
    assert "_scoutSellerKeyBadge(s.sellerKey" in scout_js
    assert "_scoutSellerKeyBadge(seller.sellerKey" in scout_js
    assert "_scoutSellerKeyBadge(cart.sellerKey" in scout_js

    with open("static/js/tag_buyout.js", "r", encoding="utf-8") as fh:
        buyout_js = fh.read()
    assert "renderTcgSellerKeyBadge(pkg.seller_key, pkg.vendor_name)" in buyout_js

    with open("static/css/custom.css", "r", encoding="utf-8") as fh:
        css = fh.read()
    assert ".tcg-seller-key-badge" in css
    assert ".tcg-seller-key-badge.copied" in css
