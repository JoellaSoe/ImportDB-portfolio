"""Marketplace metadata used by the legacy Amazon tools."""


MARKETPLACES = [
    {'id':'A1RKKUPIHCS9HS','country':'Spain','code':'ES', 'region': 'EU'},
    {'id':'A1F83G8C2ARO7P','country':'United Kingdom','code':'UK', 'region': 'EU'},
    {'id':'A13V1IB3VIYZZH','country':'France','code':'FR', 'region': 'EU'},
    {'id':'AMEN7PMS3EDWL','country':'Belgium','code':'BE', 'region': 'EU'},
    {'id':'A1805IZSGTT6HS','country':'Netherlands','code':'NL', 'region': 'EU'},
    {'id':'A1PA6795UKMFR9','country':'Germany','code':'DE', 'region': 'EU'},
    {'id':'APJ6JRA9NG5V4','country':'Italy','code':'IT', 'region': 'EU'},
    {'id':'A2NODRKZP88ZB9','country':'Sweden','code':'SE', 'region': 'EU'},
    {'id':'A1C3SOZRARQ6R3','country':'Poland','code':'PL', 'region': 'EU'},
    {'id':'A33AVAJ2PDY3EV','country':'Turkey', 'code': 'TR', 'region': 'EU'},
    {'id':'A2EUQ1WTGCTBG2','country':'Canada', 'code': 'CA', 'region': 'NA'},
    {'id':'ATVPDKIKX0DER','country':'United States of America', 'code': 'US', 'region': 'NA'},
    {'id':'A1AM78C64UM0Y8','country':'Mexico', 'code': 'MX', 'region': 'NA'},
]


REGION_BY_MARKETPLACE_ID = {m["id"]: m["region"] for m in MARKETPLACES}


MARKETPLACE_BY_ID = {m["id"]: m for m in MARKETPLACES}


def _mp_by_id(marketplace_id: str):
    return next((m for m in MARKETPLACES if m["id"] == marketplace_id), None)


def marketplace_display_label(marketplace_id):
    mp = MARKETPLACE_BY_ID.get(marketplace_id)
    if not mp:
        return marketplace_id
    return f"{mp['country']} ({mp['code']})"


def marketplace_labels_from_csv(marketplace_ids):
    ids = [value.strip() for value in (marketplace_ids or "").split(",") if value.strip()]
    return ", ".join(marketplace_display_label(marketplace_id) for marketplace_id in ids)
