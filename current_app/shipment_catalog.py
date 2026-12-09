"""Legacy shipment catalog and warehouse lookups."""

import logging

from flask import current_app

from db import fetch_all


product_info_cache = {}


product_info_by_id = {}


stelling_cache = {}


def load_product_info():
    """Load all product info (idProductInfo, ASIN, title, image) from the database once."""
    logging.debug("Current app config keys: %s", list(current_app.config.keys()))
    global product_info_cache, product_info_by_id
    query = "SELECT * FROM ProductInfo"
    rows = fetch_all(query)
    product_info_cache = {row['ASIN']: row for row in rows}
    product_info_by_id = {row['idProductInfo']: row for row in rows}


def load_stelling_cache():
    """Load stelling info by joining stellinginhoud and stellingen tables."""
    global stelling_cache
    query = """
        SELECT si.idProductInfo, s.StellingId, s.Location, s.StellingNaam, si.Stickered
        FROM stellinginhoud si
        JOIN stellingen s ON si.StellingId = s.StellingId
    """
    rows = fetch_all(query)
    stelling_cache = {}
    for row in rows:
        pid = row['idProductInfo']
        stelling_cache.setdefault(pid, []).append({
            'StellingId': row['StellingId'],
            'Location': row['Location'],
            'StellingNaam': row['StellingNaam'],
            'Stickered': row['Stickered']
        })


def get_product_image(asin):
    info = product_info_cache.get(asin, {})
    return info.get('Image')


def get_product_id(asin):
    info = product_info_cache.get(asin, {})
    return info.get('idProductInfo')


def get_product_title(asin):
    info = product_info_cache.get(asin, {})
    return info.get('ProductTitle')
