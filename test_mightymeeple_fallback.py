from unittest.mock import MagicMock

from providers.mightymeeple import MightyMeepleProvider


def _make_response(status_code: int, json_data=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = {}
    resp.text = ""
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


def test_sheoldred_in_stock_fallback_when_js_rate_limited():
    """
    When suggest.json finds an available product (e.g. Sheoldred Showcase) and
    /products/<handle>.js returns HTTP 429, search_card must report in_stock=True
    with an estimated LP/NM price rather than in_stock=False at Damaged price_min.
    """
    MightyMeepleProvider._variant_cache.clear()
    suggest_payload = {
        "resources": {
            "results": {
                "products": [
                    {
                        "title": "Sheoldred, the Apocalypse (Showcase) [Dominaria United]",
                        "handle": "sheoldred-the-apocalypse-showcase-dominaria-united",
                        "url": "/products/sheoldred-the-apocalypse-showcase-dominaria-united",
                        "available": True,
                        "price": "56.80",
                        "price_min": "56.80",
                        "price_max": "127.70",
                        "tags": ["Black", "Dominaria United", "Foil", "Normal"],
                    }
                ]
            }
        }
    }

    mock_session = MagicMock()

    def fake_get(url, timeout=8.0):
        if "suggest.json" in url:
            return _make_response(200, suggest_payload)
        return _make_response(429)

    mock_session.get.side_effect = fake_get
    provider = MightyMeepleProvider(session=mock_session)

    res = provider.search_card("Sheoldred, the Apocalypse", finish="any", fast_mode=True, max_seconds=5.0)
    assert res["in_stock"] is True
    assert res["condition"] == "In Stock"
    assert res["price"] == 107.92
    assert "sheoldred-the-apocalypse-showcase-dominaria-united" in res["product_url"]


def test_oos_product_remains_out_of_stock_when_js_rate_limited():
    """
    When suggest.json reports available=False and /products/<handle>.js returns 429,
    search_card must still return in_stock=False.
    """
    MightyMeepleProvider._variant_cache.clear()
    suggest_payload = {
        "resources": {
            "results": {
                "products": [
                    {
                        "title": "Sheoldred, the Apocalypse [Dominaria United]",
                        "handle": "sheoldred-the-apocalypse-dominaria-united",
                        "url": "/products/sheoldred-the-apocalypse-dominaria-united",
                        "available": False,
                        "price": "54.50",
                        "price_min": "54.50",
                        "price_max": "119.10",
                        "tags": ["Black", "Dominaria United", "Normal"],
                    }
                ]
            }
        }
    }

    mock_session = MagicMock()

    def fake_get(url, timeout=8.0):
        if "suggest.json" in url:
            return _make_response(200, suggest_payload)
        return _make_response(429)

    mock_session.get.side_effect = fake_get
    provider = MightyMeepleProvider(session=mock_session)

    res = provider.search_card("Sheoldred, the Apocalypse", finish="any", fast_mode=True, max_seconds=5.0)
    assert res["in_stock"] is False
    assert res["price"] == 54.50


def test_any_version_instock_skips_redundant_oos_suggest_query():
    """
    When an Any-Version lookup finds a valid in-stock match on the initial
    unavailable_products=hide suggest query (< 10 results), it skips the
    redundant unavailable_products=last suggest call.
    """
    MightyMeepleProvider._variant_cache.clear()
    suggest_urls = []

    suggest_payload = {
        "resources": {
            "results": {
                "products": [
                    {
                        "title": "Sheoldred, the Apocalypse (Showcase) [Dominaria United]",
                        "handle": "sheoldred-the-apocalypse-showcase-dominaria-united",
                        "url": "/products/sheoldred-the-apocalypse-showcase-dominaria-united",
                        "available": True,
                        "price": "56.80",
                        "price_min": "56.80",
                        "price_max": "127.70",
                        "tags": ["Black", "Dominaria United", "Normal"],
                    }
                ]
            }
        }
    }
    variant_payload = {
        "variants": [
            {"title": "Near Mint", "price": 11350, "available": False, "sku": "DMU-290-EN-NF-1"},
            {"title": "Lightly Played", "price": 10780, "available": True, "sku": "DMU-290-EN-NF-2"},
        ]
    }

    mock_session = MagicMock()

    def fake_get(url, timeout=8.0):
        if "suggest.json" in url:
            suggest_urls.append(url)
            return _make_response(200, suggest_payload)
        return _make_response(200, variant_payload)

    mock_session.get.side_effect = fake_get
    provider = MightyMeepleProvider(session=mock_session)

    res = provider.search_card("Sheoldred, the Apocalypse", finish="any")
    assert res["in_stock"] is True
    assert res["price"] == 107.80
    assert res["condition"] == "LP"
    assert len(suggest_urls) == 1
    assert "[unavailable_products]=hide" in suggest_urls[0]
