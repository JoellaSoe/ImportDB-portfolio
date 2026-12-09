# ImportDB Portfolio

ImportDB is a Flask application for managing product catalogs, warehouse stock,
purchasing, receiving, and marketplace shipments. This portfolio edition includes
the web application, server-rendered UI, browser scripts, background-worker source,
database migrations, and automated tests.

## Explore the code

| Area | Source |
| --- | --- |
| Flask application and route registration | [Entry point](current_app/app.py), [routes](current_app/routes/) |
| Product catalog, stock movements, and reservations | [Inventory](current_app/product_inventory.py), [reservations](current_app/container_reservations.py) |
| Fulfillment forecasts and shipment drafts | [Planning](current_app/fba_planning.py), [seasonality](current_app/fba_seasonality.py), [shipment model](current_app/fba_shipment_model.py) |
| Purchasing, receiving, and invoices | [Purchasing](current_app/routes/purchasing.py), [receiving](current_app/routes/receiving.py), [invoices](current_app/routes/invoices.py) |
| Browser UI | [Templates](current_app/templates/), [JavaScript](current_app/static/js/) |
| Verification | [Python and JavaScript tests](tests/), [route contract](tools/check_backend_contract.py) |

## Run the checks

Use Python 3.12 and Node.js 18 or newer. On Ubuntu, the desktop utility tests
also need Tk support (`python3-tk`).

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r current_app/requirements-production.txt pytest
python -m pytest -q -o pythonpath=current_app tests
node --test tests/*.js tests/*.cjs
python tools/check_backend_contract.py
```

The standard checks use synthetic fixtures and mocked service calls. The ten
opt-in MySQL integration tests require a separately provisioned local clone.
The migrations in [docs](docs/) are incremental and require an existing schema.

## Preview the login page

```sh
APP_ENV=development gunicorn --chdir current_app --bind 127.0.0.1:5001 app:app
```

Open `http://127.0.0.1:5001` to view the login screen. Authenticated workflows
require a separately configured MySQL database and test users. Connected
marketplace and shipping workflows require credentials supplied in your own
environment.

This edition uses example identifiers and listing content. Production credentials,
business records, generated reports, and deployment configuration were removed.
