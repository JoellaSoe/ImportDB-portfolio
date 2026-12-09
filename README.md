# ImportDB Portfolio

This source sample shows how an inventory management application turns marketplace sales and stock reports into replenishment recommendations and draft shipments.

- **Inventory planning** reconciles shared European inventory pools, accounts for product bundles, and withholds recommendations when inputs are missing or stale.
- **Demand forecasting** adjusts forecasts and stock coverage for seasonal sales patterns.
- **Shipment drafting** allocates available stock between destinations and proposes full and mixed cartons.
- **Currency conversion** parses and caches European Central Bank reference rates.

The included tests use synthetic inventory and mocked exchange-rate requests. They run without a database or marketplace credentials. The web application and deployment components are outside the scope of this sample.

## Run the tests

Use Python 3.12.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m pytest -q
```
