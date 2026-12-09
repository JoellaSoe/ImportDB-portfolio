import dpd


def test_product_cache_indexes_eu_and_us_asins(monkeypatch):
    product = {
        "idProductInfo": 42,
        "ASIN": "B0TEST0018",
        "ASIN_US": "B0TEST0021",
        "ProductTitle": "Regional ASIN product",
    }
    monkeypatch.setattr(dpd, "fetch_all", lambda _query: [product])

    dpd.load_product_info()

    assert dpd.get_product_by_asin("B0TEST0018") is product
    assert dpd.get_product_by_asin(" b0test0021 ") is product
