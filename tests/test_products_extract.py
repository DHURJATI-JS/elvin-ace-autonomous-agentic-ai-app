"""Product extraction: JSON-LD, meta tags, microdata, DOM heuristics, OCR lines and price parsing."""

# ruff: noqa: E501 - long fixture HTML and assertion lines
from __future__ import annotations

import pytest

from app.services.browser import products


@pytest.mark.parametrize("text,amount,currency", [
    ("$1,299.00", 1299.0, "USD"),
    ("1.299,00 €", 1299.0, "EUR"),
    ("₹1,29,999", 129999.0, "INR"),
    ("19,99 €", 19.99, "EUR"),
    ("USD 19.99", 19.99, "USD"),
    ("Rs. 2,499", 2499.0, "INR"),
    ("£12", 12.0, "GBP"),
    ("CA$ 45.50", 45.5, "CAD"),
    ("EUR 1.299", 1299.0, "EUR"),
    ("Price: 1 299 kr", 1299.0, "SEK"),
    ("¥ 3,980", 3980.0, "JPY"),
])
def test_find_prices(text, amount, currency):
    found = products.find_prices(text)
    assert found and found[0][0] == amount and found[0][1] == currency


def test_no_false_prices_in_words():
    assert products.find_prices("Colors 12 and Europe 2024") == []
    assert products.find_prices("Model X200, 4 cores") == []


def test_parse_amount_edge_cases():
    assert products.parse_amount("1,299") == 1299.0
    assert products.parse_amount("12,50") == 12.5
    assert products.parse_amount("1.234.567,89") == 1234567.89
    assert products.parse_amount("abc") is None
    assert products.parse_amount("0") is None


JSON_LD = """<html><head><title>Shop - Widget</title>
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[{"@type":"WebPage","name":"x"},
 {"@type":"Product","name":"Super Widget 3000","brand":{"@type":"Brand","name":"Acme"},"sku":"W3000",
  "image":["https://cdn.example.com/w.jpg"],"description":"A widget &amp; more",
  "offers":[{"@type":"Offer","price":"159.99","priceCurrency":"USD","availability":"https://schema.org/OutOfStock"},
            {"@type":"Offer","price":"149.99","priceCurrency":"USD","availability":"https://schema.org/InStock"}],
  "aggregateRating":{"ratingValue":"4.6","reviewCount":"321"},
  "additionalProperty":[{"name":"Weight","value":"1.2 kg"},{"name":"Colour","value":"Red"}]}]}
</script></head><body><h1>Super Widget</h1><span class="price">$999.00</span></body></html>"""

AGGREGATE = """<script type="application/ld+json">{"@type":["Product"],"name":"Phone",
"offers":{"@type":"AggregateOffer","lowPrice":"299","highPrice":"499","priceCurrency":"EUR"}}</script>"""

SPEC_PRICE = """<script type="application/ld+json">[{"@type":"Product","name":"Lamp",
"offers":{"@type":"Offer","priceSpecification":{"@type":"UnitPriceSpecification","price":39.5,"priceCurrency":"GBP"}}}]</script>"""

META = """<html><head><meta property="og:title" content="Fancy Lamp"><meta property="product:price:amount" content="39.50">
<meta property="product:price:currency" content="EUR"><meta property="og:site_name" content="LampStore">
<meta property="og:image" content="https://cdn/lamp.jpg"></head><body><h1>Lamp</h1></body></html>"""

MICRODATA = """<html><head><title>Kettle</title></head><body><div itemscope itemtype="https://schema.org/Product">
<h1 itemprop="name">Electric Kettle</h1><meta itemprop="priceCurrency" content="INR">
<span itemprop="price" content="1499.00">₹1,499</span></div></body></html>"""

DOM = """<html><head><title>Phone X | Store</title></head><body><h1>Phone X 128GB</h1>
<div class="product-price"><span class="a-price"><span class="a-offscreen">₹54,999.00</span></span></div>
<span class="price-old">₹59,999</span><div id="buybox-price">₹54,999.00</div></body></html>"""

BROKEN = """<script type="application/ld+json">{"@type": "Product", "name": "Broken", "offers": {"price": "10",}, }</script>"""


def test_json_ld_prefers_in_stock_offer_and_reads_specs():
    data = products.extract_product(JSON_LD, "https://shop.example.com/p/1")
    assert data["title"] == "Super Widget 3000" and data["price"] == 149.99 and data["currency"] == "USD"
    assert data["method"] == "jsonld" and data["confidence"] >= 0.9
    assert data["availability"] == "InStock" and data["brand"] == "Acme" and data["rating"] == 4.6
    assert data["reviews"] == 321 and data["specs"]["Weight"] == "1.2 kg" and data["specs"]["sku"] == "W3000"
    assert data["image"] == "https://cdn.example.com/w.jpg" and data["store"] == "shop.example.com"
    assert data["description"] == "A widget & more"


def test_aggregate_offer_and_price_specification():
    agg = products.extract_product(AGGREGATE)
    assert agg["price"] == 299.0 and agg["currency"] == "EUR" and agg["low_price"] == 299.0 and agg["high_price"] == 499.0
    spec = products.extract_product(SPEC_PRICE)
    assert spec["price"] == 39.5 and spec["currency"] == "GBP"


def test_meta_tags():
    data = products.extract_product(META, "https://lamps.example.com/x")
    assert data["title"] == "Fancy Lamp" and data["price"] == 39.5 and data["currency"] == "EUR"
    assert data["method"] == "meta" and data["image"] == "https://cdn/lamp.jpg"


def test_microdata_itemprop_price():
    data = products.extract_product(MICRODATA)
    assert data["price"] == 1499.0 and data["currency"] == "INR" and data["title"] == "Electric Kettle"


def test_dom_price_heuristic():
    data = products.extract_product(DOM, "https://store.example.in/phone")
    assert data["price"] == 54999.0 and data["currency"] == "INR" and data["method"] == "dom"
    assert data["title"] == "Phone X 128GB"


def test_lenient_json_ld_and_nothing_found():
    assert products.extract_product(BROKEN)["price"] == 10.0
    empty = products.extract_product("<html><head><title>About us</title></head><body>Hello</body></html>")
    assert empty["price"] is None and empty["title"] == "About us" and empty["method"] == ""


def test_price_from_ocr_picks_the_prominent_price():
    boxes = [
        {"text": "Phone X 128GB", "box": [10, 10, 300, 30], "conf": 0.9, "level": "line"},
        {"text": "₹54,999", "box": [10, 60, 150, 40], "conf": 0.95, "level": "line"},
        {"text": "EMI from ₹2,500/month", "box": [10, 120, 200, 14], "conf": 0.9, "level": "line"},
        {"text": "M.R.P. ₹59,999", "box": [10, 140, 120, 12], "conf": 0.9, "level": "line"},
    ]
    found = products.price_from_ocr(boxes)
    assert found["price"] == 54999.0 and found["currency"] == "INR" and found["method"] == "ocr"
    assert found["confidence"] <= 0.7  # OCR is never treated as certain
    assert products.price_from_ocr([{"text": "no prices here", "box": [0, 0, 1, 1], "conf": 1, "level": "line"}]) is None


def test_stats_and_formatting():
    points = [{"price": 100.0}, {"price": 80.0}, {"price": 90.0}]
    st = products.stats(points)
    assert st == {"count": 3, "first": 100.0, "last": 90.0, "min": 80.0, "max": 100.0, "avg": 90.0, "change_pct": -10.0}
    assert products.stats([]) == {"count": 0}
    assert products.fmt_price(1234.5, "USD") == "1,234.50 USD"
