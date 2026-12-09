# dpd.py
import json
import os
import sys
import subprocess
import datetime
import logging
import json
import mysql.connector
from zeep import Client, xsd, Settings
from zeep.plugins import HistoryPlugin
from zeep.exceptions import Fault
from zeep.helpers import serialize_object
from lxml.etree import QName
from lxml import etree
import csv
import shlex
import base64
import re
from dotenv import load_dotenv, find_dotenv

# Import our DB helper functions from db.py (assumed to be in the PYTHONPATH)
from db import get_db, fetch_all, fetch_one, execute_query, execute_insert, close_db

# ---------------------------
# CSV and Recipient Helpers
# ---------------------------
def load_recipients_csv(filename="recipients (1).csv"):
    base_path = os.path.dirname(os.path.abspath(__file__))
    file_path = os.path.join(base_path, filename)
    recipients = []
    with open(file_path, newline='', encoding="utf-8") as csvfile:
        import csv
        reader = csv.DictReader(csvfile, delimiter=";")
        for row in reader:
            recipients.append(row)
    return recipients

def normalize_recipient(rec: dict) -> dict:
    """
    Return just the fields DPD needs, trimmed. Missing keys become ''.
    """
    return {
        'name1': rec.get('recipient_name1', '').strip(),
        'name2': rec.get('recipient_name2', '').strip(),
        'country': rec.get('recipient_country', '').strip() or 'GB',
        'zipCode': rec.get('recipient_zip', '').strip().replace(' ', ''),
        'city': rec.get('recipient_city', '').strip(),
        'street': rec.get('recipient_street', '').strip(),
        'houseNo': rec.get('recipient_houseNo', '').strip(),
    }

def validate_recipient_for_dpd(rec: dict):
    """
    DPD requires non-empty street/houseNo/zipCode/city/country for international.
    Raise ValueError with a useful message if invalid.
    """
    required = ['street', 'houseNo', 'zipCode', 'city', 'country']
    missing = [k for k in required if not rec.get(k)]
    if missing:
        raise ValueError(f"Recipient missing required fields for DPD: {', '.join(missing)}")

def find_recipient_for_fc(fc_code: str, recipients: list[dict]) -> dict | None:
    """
    Try to match the FC code against recipient_name1/name2 (e.g., contains 'LBA4').
    """
    if not fc_code:
        return None
    fc_norm = fc_code.strip().lower()
    for rec in recipients:
        name1 = (rec.get('recipient_name1') or '').lower()
        name2 = (rec.get('recipient_name2') or '').lower()
        if fc_norm in name1 or fc_norm in name2:
            return rec
    return None


# ---------------------------
# Debug Logging Setup
# ---------------------------
logging.basicConfig(level=logging.DEBUG)

# File names for credentials and token cache
CREDENTIALS_FILE = "dpd_credentials.json"
TOKEN_CACHE_FILE = "dpd_auth.json"

# Default WSDL URLs (change to the live URL when ready)
DEFAULT_LOGIN_WSDL_URL = "https://wsshipper.dpd.nl/soap/WSDL/LoginServiceV21.wsdl"
DEFAULT_SHIPMENT_WSDL_URL = "https://wsshipper.dpd.nl/soap/WSDL/ShipmentServiceV35.wsdl"
DEFAULT_TRACKING_WSDL_URL = "https://wsshipper.dpd.nl/soap/WSDL/ParcelLifeCycleServiceV20.wsdl"

# Global caches for product info
product_info_cache = {}
product_info_by_id = {}

def base64_encode_pdf(filename):
    """Reads a PDF file from disk and returns its base64-encoded string."""
    with open(filename, 'rb') as f:
        return base64.b64encode(f.read()).decode('utf-8')

# ---------------------------
# Database Access Functions
# ---------------------------
def load_product_info():
    """Load product information and index it by both EU and US ASIN."""
    global product_info_cache, product_info_by_id
    query = "SELECT * FROM ProductInfo"
    rows = fetch_all(query)
    product_info_cache = {}
    for row in rows:
        for asin_field in ("ASIN", "ASIN_US"):
            asin = str(row.get(asin_field) or "").strip().upper()
            if asin:
                product_info_cache[asin] = row
    product_info_by_id = {row['idProductInfo']: row for row in rows}
    logging.info(
        "Loaded product info cache with %d ASIN aliases for %d products",
        len(product_info_cache),
        len(product_info_by_id),
    )

def get_shipments_from_db(shipment_id):
    """
    Fetch shipments from the database.
    If shipment_id is provided, fetch one record and wrap it in a list; otherwise, fetch all.
    Convert JSON columns 'boxes' and 'item' to Python objects.
    """
    if shipment_id:
        result = fetch_one("SELECT * FROM amazon_shipments WHERE shipment_id = %s ORDER BY created_at DESC", (shipment_id,))
        results = [result] if result else []
    else:
        results = fetch_all("SELECT * FROM amazon_shipments ORDER BY created_at DESC")

    for shipment in results:
        shipment['boxes'] = json.loads(shipment['boxes']) if shipment.get('boxes') else []
        shipment['item'] = json.loads(shipment['item']) if shipment.get('item') else {}
    return results

def get_purchase_price(idProductInfo):
    """Retrieve the price_per_unit from PurchaseDetails for a given product (left join on idProductInfo)."""
    result = fetch_one("SELECT price_per_unit FROM PurchaseDetails WHERE idProductInfo = %s LIMIT 1", (idProductInfo,))
    if result and result.get("price_per_unit") is not None:
        return result["price_per_unit"]
    return 0

def get_product_by_asin(asin):
    """Return the product information from the cache based on ASIN."""
    normalized_asin = str(asin or "").strip().upper()
    return product_info_cache.get(normalized_asin)

# ---------------------------
# Helper Functions for Parsing and User Input
# ---------------------------
def extract_fc_from_shipment_name(name: str) -> str | None:
    """
    Extract trailing FC code from shipment name, e.g. '...-LBA4' -> 'LBA4'.
    Returns None if not found.
    """
    if not name:
        return None
    m = re.search(r'-([A-Z0-9]{3,6})\s*$', name.strip())
    return m.group(1) if m else None


def parse_weight(weight_str):
    """
    Parses a weight string like "10 KG" and returns the weight in grams as an integer.
    (Assumes that the unit is either KG or already in grams.)
    """
    try:
        parts = weight_str.split()
        value = float(parts[0])
        unit = parts[1].upper() if len(parts) > 1 else "KG"
    except Exception as e:
        logging.error("Error parsing weight '%s': %s", weight_str, e)
        return 0
    if unit == "KG":
        return int(value * 1000)
    return int(value)

def parse_dimensions(dimensions_str):
    """
    Parses a dimensions string like "60x60x60 (CM)" and returns a concatenated string
    with each number padded to 3 digits (e.g., "060060060").
    """
    try:
        dims = dimensions_str.split("x")
        dims_clean = []
        for d in dims:
            d_clean = ''.join(filter(str.isdigit, d))
            if d_clean:
                dims_clean.append(d_clean.zfill(3))
        return "".join(dims_clean)
    except Exception as e:
        logging.error("Error parsing dimensions '%s': %s", dimensions_str, e)
        return "000000000"

def get_field_value(field_name, product_title, asin, current_value, override_key, prompt_message, interactive, overrides, missing_fields):
    if current_value:
        return current_value
    if overrides and override_key in overrides:
        return overrides[override_key]
    if interactive:
        return input(prompt_message)
    else:
        missing_fields.append({
            "asin": asin,
            "product_title": product_title,
            "field": field_name,
            "prompt": prompt_message,
            "override_key": override_key  # Ensure this key is set
        })
        return None

def store_single_dpd_label_in_db(shipment_id, dpd_request_payload, dpd_label):
    """
    Merge JUST one label+request into amazon_shipments.{dpd_request, dpd_labels}
    matched by customerReferenceNumber1.
    """
    row = fetch_one("SELECT dpd_request, dpd_labels FROM amazon_shipments WHERE shipment_id = %s", (shipment_id,))
    existing_labels = []
    existing_requests = []

    if row:
        try:
            if row.get("dpd_labels"):
                existing_labels = json.loads(row["dpd_labels"])
        except Exception:
            existing_labels = []
        try:
            if row.get("dpd_request"):
                existing_requests = json.loads(row["dpd_request"])
                if not isinstance(existing_requests, list):
                    existing_requests = []
        except Exception:
            existing_requests = []

    cref = dpd_label.get("customerReferenceNumber1")
    if not cref:
        # fall back to payload's CR1
        cref = dpd_request_payload["order"]["parcels"][0]["customerReferenceNumber1"]

    # Merge labels
    merged_labels = []
    replaced = False
    for lab in existing_labels:
        if lab.get("customerReferenceNumber1") == cref:
            merged_labels.append(dpd_label)
            replaced = True
        else:
            merged_labels.append(lab)
    if not replaced:
        merged_labels.append(dpd_label)

    # Merge requests
    merged_requests = []
    replaced_r = False
    for req in existing_requests:
        try:
            cr = req["order"]["parcels"][0]["customerReferenceNumber1"]
        except Exception:
            cr = None
        if cr == cref:
            merged_requests.append(dpd_request_payload)
            replaced_r = True
        else:
            merged_requests.append(req)
    if not replaced_r:
        merged_requests.append(dpd_request_payload)

    execute_query(
        "UPDATE amazon_shipments SET dpd_request = %s, dpd_labels = %s WHERE shipment_id = %s",
        (json.dumps(merged_requests), json.dumps(merged_labels), shipment_id)
    )

# ---------------------------
# Dynamic Payload Builder (Refactored)
# ---------------------------
with open(os.path.join(os.path.dirname(__file__), 'country_codes.json'), 'r') as cc:
    country_codes = json.load(cc)

def build_payload_for_shipment(shipment, interactive=True, overrides=None, missing_fields=None):
    """
    Build one or more payloads for a given shipment record.
    If interactive is False, then any missing required field is recorded in missing_fields.
    Returns a tuple: (payloads, missing_fields)
    """
    if missing_fields is None:
        missing_fields = []
    payloads = []
    # Use the shipment confirmation ID (FBA number) for the customer reference base
    fba_number = shipment.get("shipment_confirmation_id", "FBA_UNKNOWN")

    # Define allowed HSCode to product description mapping.
    hs_code_to_content = {
        "95030049": "Plastic Figure",
        "95030021": "Plastic Figure",
        "95030035": "Plastic Constructional Toys",
        "95030039": "Plastic Constructional",
        "95030041": "Stuffed Toys",
        "95030055": "Toy Musical instrument",
        "95030061": "Wooden puzzle",
        "95030069": "Puzzle",
        "95030070": "Toy construction set",
        "95030075": "Plastic toy with a motor",
        "95030079": "Non-Plastic Toys with a motor",
        "95030085": "Die-cast metal miniature models",
        "95030087": "Interactive education toy",
        "95030095": "Plastic toy",
        "95030099": "Toy",
        "95044000": "Playing Cards",
        "95049080": "Board Games",
        "61044400": "Synthetic Dress",
        "61044300": "Nylon Dress"
    }

    # Load CSV recipients and try to find a matching record based on the shipment destination
    recipients = load_recipients_csv("recipients (1).csv")
    destination = shipment.get("item", {}).get("destination", {})
    dest_address = destination.get("address", {})
    warehouse_id = destination.get("warehouseId", "").strip()
    name1 = f"C/O Amazon Fulfillment Center {warehouse_id}"
    shipment_name = shipment.get("shipment_name") or ""
    fc_code = extract_fc_from_shipment_name(shipment_name)
    logging.info(f"Destingaytion: {dest_address}")

    csv_recipient = find_recipient_for_fc(fc_code, recipients)
    if csv_recipient:
        dynamic_recipient = {
            "name1": csv_recipient["recipient_name1"],
            "name2": csv_recipient["recipient_name2"],
            "street": csv_recipient["recipient_street1"],
            "houseNo": csv_recipient["recipient_house_no"],
            "country": csv_recipient["recipient_country"],
            "zipCode": csv_recipient["recipient_zip"],
            "city": csv_recipient["recipient_city"],
            "contact": csv_recipient["recipient_contact_person"],
            "phone": csv_recipient["recipient_phone"],
            "email": csv_recipient["recipient_email"]
        }
    else:
        # Fallback to your original logic if no CSV match is found.
        dynamic_recipient = {
            "name1": name1,
            "name2": "Importtoys",
            "street": dest_address.get("addressLine1", "Unit IP9 Toronto Way"),
            "houseNo": "",
            "country": dest_address.get("countryCode", "GB"),
            "zipCode": dest_address.get("postalCode", "DN110GU"),
            "city": dest_address.get("city", "DONCASTER"),
            "contact": "Joost Huijbers",
            "phone": "+31651405467",
            "email": "contact-1@example.test"
        }

    # Process each box entry in the shipment
    for box_entry in shipment.get("boxes", []):
        box_count = int(box_entry.get("count", 1))
        weight_str = box_entry.get("weight", "0 KG")
        gross_weight = parse_weight(weight_str)
        # Adjust conversion if needed, keeping gross_weight as a float for now:
        gross_weight = gross_weight / 10.0
        dimensions_str = box_entry.get("dimensions", "")
        volume_str = parse_dimensions(dimensions_str)

        if box_entry.get("items"):
            items = box_entry["items"]
            total_items = sum(int(item.get("quantity", 1)) for item in items)
            commercial_invoice_lines = []
            computed_weights = []  # Store float weights
            total_amount_line = 0  # Initialize total customs amount

            for item in items:
                asin = item.get("asin")
                quantity = int(item.get("quantity", 1))
                product = get_product_by_asin(asin)
                product_title = product.get("ProductTitle", "Unknown") if product else "Unknown"

                # Handle HSCode
                hs_code = product.get("HSCode") if product and product.get("HSCode") else None
                if hs_code:
                    hs_code = str(hs_code).strip()
                hs_code = get_field_value("hs_code", product_title, asin, hs_code,
                                        f"{asin}_hs_code",
                                        f"Enter HSCode for product '{product_title}' (ASIN: {asin}): ",
                                        interactive, overrides, missing_fields)
                if hs_code == "95030081":
                    if interactive:
                        while hs_code == "95030081":
                            print("HSCode 95030081 (Toy Weapons) is not accepted. Please enter a valid HSCode.")
                            hs_code = input(f"Enter HSCode for product '{product_title}' (ASIN: {asin}): ")
                    else:
                        missing_fields.append({
                            "asin": asin,
                            "product_title": product_title,
                            "field": "hs_code",
                            "prompt": f"HSCode 95030081 (Toy Weapons) is not accepted. Please provide a valid HSCode for product '{product_title}' (ASIN: {asin})."
                        })
                        hs_code = None

                # Handle Country mapping
                Country = product.get("Country") if product and product.get("Country") else None
                if Country:
                    Country = Country.strip()  # Remove extra whitespace
                Country = get_field_value("country", product_title, asin, Country,
                                        f"{asin}_country",
                                        f"Enter Country for product '{product_title}' (ASIN: {asin}): ",
                                        interactive, overrides, missing_fields)
                if Country and len(Country) >= 3:
                    if Country in country_codes:
                        Country = country_codes.get(Country)
                    else:
                        logging.info(f"No mapping found for {Country}, using original value.")


                # Calculate purchase price and amount_line for this item
                purchase_price = get_purchase_price(product.get("idProductInfo")) if product else 0
                if not purchase_price or purchase_price == 0:
                    purchase_price = get_field_value("price", product_title, asin, None,
                                            f"{asin}_price",
                                            f"Enter price per unit for product '{product_title}' (ASIN: {asin}): ",
                                            interactive, overrides, missing_fields)
                if purchase_price is None:
                    purchase_price = 0
                else:
                    try:
                        purchase_price = float(purchase_price)
                    except Exception as e:
                        logging.error("Error converting purchase price: %s", e)
                        purchase_price = 0
                price_in_cents = purchase_price * 100

                amount_line = int(quantity * round(price_in_cents))
                total_amount_line += amount_line  # Accumulate total value

                # Determine customs content
                if hs_code in hs_code_to_content:
                    customs_content = hs_code_to_content[hs_code]
                else:
                    customs_content = get_field_value("customs_content", product_title, asin, None,
                                                    f"{asin}_customs_content",
                                                    f"Enter Product omschrijving for product '{product_title}' (ASIN: {asin}): ",
                                                    interactive, overrides, missing_fields)
                content = product_title

                # Calculate the weight for this product as a float
                item_weight_float = (gross_weight / total_items) * quantity
                computed_weights.append(item_weight_float)

                commercial_invoice_line = {
                    "customsTarif": str(hs_code) if hs_code else "",
                    "receiverCustomsTarif": str(hs_code) if hs_code else "",
                    "content": content,
                    "grossWeight": item_weight_float,  # will adjust later
                    "itemsNumber": quantity,
                    "amountLine": amount_line,
                    "customsOrigin": Country if Country else ""
                }
                commercial_invoice_lines.append(commercial_invoice_line)

            # Now round each computed weight to the nearest integer and adjust the last item if needed
            rounded_weights = [round(w) for w in computed_weights]
            total_rounded = sum(rounded_weights)
            diff = int(round(gross_weight)) - total_rounded
            if rounded_weights:
                rounded_weights[-1] += diff  # Adjust last item's weight

            for i, line in enumerate(commercial_invoice_lines):
                line["grossWeight"] = rounded_weights[i]

        else:
            # Handling for boxes with no declared items remains the same.
            pass

        # Build payload for each box using total_amount_line for the customs amounts
        for i in range(1, box_count + 1):
            customer_reference = f"{fba_number}-{i:02d}"
            dynamic_payload = {
                "printOptions": {
                    "printerLanguage": "PDF",
                    "paperFormat": "A6"
                },
                "order": {
                    "generalShipmentData": {
                        "sendingDepot": "0516",
                        "product": "B2C",
                        "sender": {
                            "name1": "Importtoys B.V.",
                            "street": "Amperestraat",
                            "houseNo": "1",
                            "country": "NL",
                            "zipCode": "1446TP",
                            "city": "Purmerend",
                            "phone": "+31651405467",
                            "email": "contact-1@example.test",
                            "eoriNumber": "NL853091304",
                            "vatNumber": "NL853091304B01",
                            "destinationCountryRegistration": "GB270355808000"
                        },
                        "recipient": dynamic_recipient
                    },
                    "parcels": [
                        {
                            "customerReferenceNumber1": customer_reference,
                            "customerReferenceNumber2": "",
                            "volume": volume_str,
                            "weight": round(gross_weight),
                            "international": {
                                "parcelType": "false",
                                "customsAmount": total_amount_line,  # Use the aggregated value
                                "customsCurrency": "EUR",
                                "customsAmountEx": total_amount_line,  # Same for customsAmountEx
                                "customsCurrencyEx": "EUR",
                                "clearanceCleared": "N",
                                "prealertStatus": "S03",
                                "exportReason": "01",
                                "customsTerms": "06",
                                "commercialInvoiceConsignee": {
                                    "name1": "Importtoys B.V.",
                                    "name2": "",
                                    "street": "Zuiderweg",
                                    "houseNo": "11",
                                    "zipCode": "1456NC",
                                    "city": "Wijdewormer",
                                    "country": "NL",
                                    "email": "contact-1@example.test",
                                    "eoriNumber": "GB270355808000",
                                    "vatNumber": "270355808"
                                },
                                "commercialInvoiceConsignor": {
                                    "name1": "Importtoys B.V.",
                                    "name2": "",
                                    "street": "Zuiderweg",
                                    "houseNo": "11",
                                    "zipCode": "1456NC",
                                    "city": "Wijdewormer",
                                    "country": "NL",
                                    "email": "contact-1@example.test",
                                    "eoriNumber": "NL853091304",
                                    "vatNumber": "NL853091304B01"
                                },
                                "customsContent": customs_content,
                                "customsInvoice": f"{fba_number}",
                                "customsInvoiceDate": datetime.date.today().strftime("%Y%m%d"),
                                "comment2": "",
                                "commercialInvoiceLine": commercial_invoice_lines
                            }
                        }
                    ],
                    "productAndServiceData": {
                        "orderType": "consignment"
                    }
                }
            }
            payloads.append(dynamic_payload)

    return payloads, missing_fields

# ---------------------------
# DPD SOAP API Functions
# ---------------------------
def load_credentials(filename):
    # Build the absolute path relative to this script's location.
    script_dir = os.path.dirname(os.path.abspath(__file__))
    abs_path = os.path.join(script_dir, filename)

    if os.path.exists(abs_path):
        with open(abs_path, 'r', encoding='utf-8') as f:
            return json.load(f)

    dotenv_path = find_dotenv()
    if dotenv_path:
        load_dotenv(dotenv_path)

    credentials = {
        "USERNAME": os.getenv("DPD_USERNAME") or os.getenv("USERNAME"),
        "PASSWORD": os.getenv("DPD_PASSWORD") or os.getenv("PASSWORD"),
        "MESSAGE_LANGUAGE": os.getenv("DPD_MESSAGE_LANGUAGE") or os.getenv("MESSAGE_LANGUAGE") or "nl_NL",
        "Login_Service_2.1": os.getenv("DPD_LOGIN_SERVICE_WSDL")
        or os.getenv("DPD_LOGIN_WSDL_URL")
        or os.getenv("LOGIN_SERVICE_2_1")
        or DEFAULT_LOGIN_WSDL_URL,
        "Shipment_Service_3.5": os.getenv("DPD_SHIPMENT_SERVICE_WSDL")
        or os.getenv("DPD_SHIPMENT_WSDL_URL")
        or os.getenv("SHIPMENT_SERVICE_3_5")
        or DEFAULT_SHIPMENT_WSDL_URL,
        "Parcel LifeCycle Service 2.0": os.getenv("DPD_TRACKING_SERVICE_WSDL")
        or os.getenv("DPD_TRACKING_WSDL_URL")
        or os.getenv("PARCEL_LIFECYCLE_SERVICE_2_0")
        or DEFAULT_TRACKING_WSDL_URL,
    }

    missing = [key for key in ("USERNAME", "PASSWORD") if not credentials.get(key)]
    if missing:
        raise FileNotFoundError(
            f"Credentials file '{abs_path}' not found and missing DPD env vars: {', '.join(missing)}. "
            "Set DPD_USERNAME/DPD_PASSWORD or legacy USERNAME/PASSWORD in .env."
        )

    logging.info("Loaded DPD credentials from environment")
    return credentials

def save_auth_token(response, filename):
    token_data = {
        'delisId': response.delisId,
        'customerUid': response.customerUid,
        'authToken': response.authToken,
        'depot': response.depot,
        'authTokenExpires': response.authTokenExpires.isoformat()
    }
    with open(filename, 'w') as f:
        json.dump(token_data, f, indent=4)
    return token_data

def load_auth_token(filename):
    if not os.path.exists(filename):
        return None
    with open(filename, 'r') as f:
        return json.load(f)

def is_token_valid(token_info):
    expires_str = token_info.get('authTokenExpires')
    if not expires_str:
        return False
    try:
        expires_dt = datetime.datetime.fromisoformat(expires_str)
    except ValueError:
        return False
    if expires_dt.tzinfo is None:
        expires_dt = expires_dt.replace(tzinfo=datetime.timezone.utc)
    now = datetime.datetime.now(datetime.timezone.utc)
    return now < expires_dt

def get_dpd_auth_token(credentials):
    wsdl_url = credentials.get("Login_Service_2.1", DEFAULT_LOGIN_WSDL_URL)
    username = credentials.get("USERNAME")
    password = credentials.get("PASSWORD")
    message_language = credentials.get("MESSAGE_LANGUAGE", "nl_NL")

    client = Client(wsdl_url)
    try:
        response = client.service.getAuth(
            delisId=username,
            password=password,
            messageLanguage=message_language
        )
        logging.info("Received auth token from DPD")
        return response
    except Fault as fault:
        logging.error("SOAP Fault during authentication: %s", fault)
        return None

def create_shipment_order(credentials, token, order_data):
    """
    Sends the order_data payload to the DPD Shipment Service.
    If the token is expired, the function will attempt to refresh it and retry.
    Returns a dict with keys "pdf_filename" and "parcelLabelNumber" on success.
    """
    wsdl_url = DEFAULT_SHIPMENT_WSDL_URL
    client = Client(wsdl_url)

    auth_element = client.get_element("{http://dpd.com/common/service/types/Authentication/2.0}authentication")

    def make_call(token):
        header_obj = auth_element(
            delisId=token["delisId"],
            authToken=token["authToken"],
            messageLanguage=credentials["MESSAGE_LANGUAGE"]
        )
        return client.service.storeOrders(_soapheaders=[header_obj], **order_data)

    try:
        response = make_call(token)
        logging.info("Shipment order created successfully for payload with customer reference: %s",
                    order_data["order"]["parcels"][0]["customerReferenceNumber1"])

        # Process response (save PDF, etc.)
        pdf_data = response.parcellabelsPDF
        customer_ref = order_data["order"]["parcels"][0]["customerReferenceNumber1"]
        pdf_filename = f"parcel_label_{order_data['order']['parcels'][0]['customerReferenceNumber1']}.pdf"
        with open(pdf_filename, "wb") as pdf_file:
            pdf_file.write(pdf_data)
        logging.info("PDF saved as %s", pdf_filename)

        pdf_base64 = base64_encode_pdf(pdf_filename)

        # Extract tracking number using attribute access
        tracking_number = None
        if response.shipmentResponses:
            shipment_response = response.shipmentResponses[0]
            if shipment_response.parcelInformation:
                tracking_number = shipment_response.parcelInformation[0].parcelLabelNumber

        logging.info("Label created: %s with tracking number: %s", pdf_filename, tracking_number)
        return {
            "pdf_filename": pdf_filename,
            "pdf_base64": pdf_base64,
            "parcelLabelNumber": tracking_number,
            "customerReferenceNumber1": customer_ref
        }
    except Fault as fault:
        fault_str = str(fault).lower()
        if "expired" in fault_str or "verlopen" in fault_str or "err_delicom_token_expired" in fault_str:
            logging.info("Token appears to be expired. Refreshing token...")
            new_token_response = get_dpd_auth_token(credentials)
            if new_token_response:
                token = save_auth_token(new_token_response, TOKEN_CACHE_FILE)
                logging.info("New DPD token obtained; expires=%s", token.get("authTokenExpires"))
                try:
                    response = make_call(token)
                    logging.info("Shipment order created successfully after token refresh.")
                    pdf_data = response.parcellabelsPDF
                    pdf_filename = f"parcel_label_{order_data['order']['parcels'][0]['customerReferenceNumber1']}.pdf"
                    with open(pdf_filename, "wb") as pdf_file:
                        pdf_file.write(pdf_data)
                    logging.info("PDF saved as %s", pdf_filename)
                    parcelLabelNumber = getattr(response, 'parcelLabelNumber', None)
                    return {"pdf_filename": pdf_filename, "parcelLabelNumber": parcelLabelNumber}
                except Fault as fault_retry:
                    logging.error("Failed to create shipment order after token refresh: %s", fault_retry)
            else:
                logging.error("Failed to refresh token.")
        else:
            logging.error("SOAP Fault during shipment creation: %s", fault)
    except Exception as e:
        logging.error("Error during shipment creation: %s", e)
    return None

def get_tracking_wsdl_url(credentials: dict, wsdl_url: str | None = None) -> str:
    return (
        wsdl_url
        or credentials.get("Parcel LifeCycle Service 2.0")
        or credentials.get("ParcelLifecycle Service 2.0")
        or credentials.get("DPD_TRACKING_WSDL_URL")
        or DEFAULT_TRACKING_WSDL_URL
    )


def resolve_parcel_label_number(credentials: dict, token: dict, tracking_id: str, wsdl_url: str | None = None) -> str | None:
    """
    Accepts either a parcelLabelNumber (typically 14+ digits) or a 'web number' (IO..., GB..., etc.).
    If it's not numeric, resolve via getParcelLabelNumberForWebNumber.
    """
    s = str(tracking_id).strip()
    if s.isdigit() and len(s) >= 14:
        return s

    settings = Settings(strict=False, xml_huge_tree=True)
    history = HistoryPlugin()
    try:
        wsdl_url = get_tracking_wsdl_url(credentials, wsdl_url)
        client = Client(wsdl_url, settings=settings, plugins=[history])
        auth_element = client.get_element("{http://dpd.com/common/service/types/Authentication/2.0}authentication")
        header_obj = auth_element(
            delisId=token["delisId"],
            authToken=token["authToken"],
            messageLanguage=credentials.get("MESSAGE_LANGUAGE", "en_EN"),
        )
        resp = client.service.getParcelLabelNumberForWebNumber(_soapheaders=[header_obj], webNumber=s)
        data = serialize_object(resp) or {}
        d = data.get("getParcelLabelNumberForWebNumberResponse", data)
        pln = d.get("parcelLabelNumber")
        if pln:
            logging.debug("Resolved tracking '%s' -> parcelLabelNumber '%s'", s, pln)
            return str(pln).strip()
        logging.warning("Could not resolve web number '%s' to a parcelLabelNumber", s)
    except Fault as fault:
        _log_soap_error(history, f"DPD getParcelLabelNumberForWebNumber fault ({s})")
        logging.error("DPD getParcelLabelNumberForWebNumber fault (%s): %s", s, fault)
    except Exception as e:
        _log_soap_error(history, f"DPD resolve_parcel_label_number error ({s})")
        logging.error("DPD resolve_parcel_label_number error (%s): %s", s, e)
    return None


def get_parcel_tracking_data(credentials: dict, token: dict, parcel_label_number: str, wsdl_url: str | None = None) -> dict | None:
    """
    Calls ParcelLifeCycleService.getTrackingData and returns a dict. Emits raw SOAP + JSON to logs.
    Uses non-strict parsing to tolerate element order/unknown fields.
    """
    settings = Settings(strict=False, xml_huge_tree=True)
    history = HistoryPlugin()
    try:
        wsdl_url = get_tracking_wsdl_url(credentials, wsdl_url)
        client = Client(wsdl_url, settings=settings, plugins=[history])
        auth_element = client.get_element("{http://dpd.com/common/service/types/Authentication/2.0}authentication")
        header_obj = auth_element(
            delisId=token["delisId"],
            authToken=token["authToken"],
            messageLanguage=credentials.get("MESSAGE_LANGUAGE", "en_EN"),
        )
        resp = client.service.getTrackingData(_soapheaders=[header_obj], parcelLabelNumber=str(parcel_label_number))
        data = serialize_object(resp)

        # Raw SOAP (pretty) + compact JSON for grep
        _log_soap_ok(history, f"DPD getTrackingData SOAP for {parcel_label_number}")
        _log_tracking_json(parcel_label_number, data)
        _log_tracking_summary(parcel_label_number, data)

        return data
    except Fault as fault:
        _log_soap_error(history, f"DPD ParcelLifeCycle getTrackingData SOAP fault for {parcel_label_number}")
        logging.error("DPD ParcelLifeCycle getTrackingData SOAP fault for %s: %s", parcel_label_number, fault)
    except Exception as e:
        _log_soap_error(history, f"DPD ParcelLifeCycle getTrackingData error for {parcel_label_number}")
        logging.error("DPD ParcelLifeCycle getTrackingData error for %s: %s", parcel_label_number, e)
    return None


def tracking_seen_in_country(tracking_data: dict, country_markers: tuple[str, ...] = ("(GB)", "(UK)")) -> bool:
    """True if any status/location shows a GB/UK marker."""
    statuses = _extract_statuses(tracking_data)
    for st in statuses:
        # location can be dict with 'content' or a plain string
        loc = st.get("location")
        content = (loc.get("content", "") if isinstance(loc, dict) else (loc or "")).upper()
        if any(m.upper() in content for m in country_markers):
            return True
        # sometimes appears in description lines
        desc = st.get("description", {})
        lines = desc.get("content") if isinstance(desc, dict) else None
        if isinstance(lines, list):
            for line in lines:
                line_text = str(line.get("content", "") if isinstance(line, dict) else line).upper()
                if any(m.upper() in line_text for m in country_markers):
                    return True
    return False

# ---------- Logging helpers ----------

def _extract_statuses(tracking_data: dict) -> list:
    d = tracking_data or {}
    d = d.get("getTrackingDataResponse", d)
    d = d.get("trackingresult", d)
    statuses = d.get("statusInfo", [])
    return statuses or []

def _log_tracking_json(pln: str, data: dict) -> None:
    try:
        logging.info("DPD tracking RAW JSON (PLN %s): %s", pln, json.dumps(data, ensure_ascii=False))
    except Exception:
        logging.info("DPD tracking RAW JSON (PLN %s): %r", pln, data)

def _log_tracking_summary(pln: str, data: dict) -> None:
    statuses = _extract_statuses(data)
    logging.info("DPD tracking SUMMARY (PLN %s): %d statuses", pln, len(statuses))
    for st in statuses:
        when = st.get("date") or st.get("dateTime") or st.get("eventTimestamp") or ""
        code = st.get("status") or st.get("statusHasBeenReached") or ""
        label = st.get("label") or ""
        loc = st.get("location")
        loc_text = loc.get("content", "") if isinstance(loc, dict) else (loc or "")
        logging.info("  - %s | %s | %s | %s", when, code, label, loc_text)

def _log_soap_ok(history: HistoryPlugin, prefix: str) -> None:
    try:
        if history.last_received:
            xml = etree.tostring(history.last_received["envelope"], pretty_print=True, encoding=str)
            logging.debug("%s\n%s", prefix, xml)
    except Exception:
        pass

def _log_soap_error(history: HistoryPlugin, prefix: str) -> None:
    try:
        if history.last_received:
            xml = etree.tostring(history.last_received["envelope"], pretty_print=True, encoding=str)
            logging.error("%s — RAW SOAP:\n%s", prefix, xml)
    except Exception:
        pass


# ---------------------------
# Main Process Function
# ---------------------------

def store_dpd_data_in_db(shipment_id, dpd_request_data, dpd_labels_data):
    """
    Updates the amazon_shipments row for 'shipment_id', storing:
      - dpd_request = JSON of the payload(s) you sent
      - dpd_labels  = JSON of label data (base64 PDFs, references, etc.)
    """
    sql = """
        UPDATE amazon_shipments
        SET dpd_request = %s, dpd_labels = %s
        WHERE shipment_id = %s
    """
    execute_query(sql, (
        json.dumps(dpd_request_data),
        json.dumps(dpd_labels_data),
        shipment_id
    ))

def process_shipment(shipment_id, interactive=True, overrides=None, target_box_index=None):
    """
    If target_box_index (1-based) is provided:
      - build payloads as usual but only SEND the matching payload
      - upsert only that label into dpd_labels
      - return a single-label list
    Otherwise:
      - process all payloads and overwrite dpd_labels with all labels
    """
    load_product_info()

    try:
        credentials = load_credentials(CREDENTIALS_FILE)
    except FileNotFoundError as e:
        logging.error(e)
        return {"status": "error", "message": str(e)}

    cached_token = load_auth_token(TOKEN_CACHE_FILE)
    if cached_token and is_token_valid(cached_token):
        logging.info("Using cached DPD token; expires=%s", cached_token.get("authTokenExpires"))
        token = cached_token
    else:
        logging.info("Cached token missing or expired. Requesting new token...")
        auth_response = get_dpd_auth_token(credentials)
        if auth_response:
            token = save_auth_token(auth_response, TOKEN_CACHE_FILE)
            logging.info("New DPD token saved; expires=%s", token.get("authTokenExpires"))
        else:
            logging.error("Failed to retrieve new auth token.")
            return {"status": "error", "message": "Authentication failed."}

    shipments = get_shipments_from_db(shipment_id)
    if not shipments:
        return {"status": "error", "message": f"No shipments found for shipment_id: {shipment_id}"}

    all_payloads = []
    overall_missing_fields = []
    for shipment in shipments:
        payloads, missing_fields = build_payload_for_shipment(
            shipment, interactive, overrides, missing_fields=[]
        )
        logging.info("Number of payloads generated: %d", len(payloads))
        overall_missing_fields.extend(missing_fields)
        all_payloads.extend(payloads)

    if overall_missing_fields:
        return {"status": "needs_input", "missing_fields": overall_missing_fields}

    # If we target a single box, find the matching payload by customerReferenceNumber1
    payloads_to_send = all_payloads
    selected_cref = None
    if target_box_index is not None:
        # 1-based index to "FBA...-NN"
        fba_number = shipments[0].get("shipment_confirmation_id", "FBA_UNKNOWN")
        selected_cref = f"{fba_number}-{int(target_box_index):02d}"
        payloads_to_send = [p for p in all_payloads
                            if p["order"]["parcels"][0]["customerReferenceNumber1"] == selected_cref]
        if not payloads_to_send:
            return {"status": "error", "message": f"Target box {target_box_index} not found"}

    labels = []
    for payload in payloads_to_send:
        logging.info("Creating shipment order with payload for customer reference: %s",
                    payload["order"]["parcels"][0]["customerReferenceNumber1"])
        label_info = create_shipment_order(credentials, token, payload)
        if label_info:
            # ensure CR1 is present in the label record for merging
            label_info.setdefault(
                "customerReferenceNumber1",
                payload["order"]["parcels"][0]["customerReferenceNumber1"]
            )
            labels.append(label_info)
            logging.info("Label created: %s with tracking number: %s",
                         label_info.get("pdf_filename"), label_info.get("parcelLabelNumber"))
        else:
            logging.error("Failed to create shipment order for payload with customer reference: %s",
                          payload["order"]["parcels"][0]["customerReferenceNumber1"])

    logging.info("Total number of labels generated: %d", len(labels))
    if not labels:
        return {"status": "error", "message": "No shipment orders were successfully created."}

    if target_box_index is None:
        # Full set overwrite (old behavior)
        store_dpd_data_in_db(shipment_id, payloads_to_send, labels)
        return {"status": "success", "labels": labels}
    else:
        # Upsert just the targeted one
        store_single_dpd_label_in_db(shipment_id, payloads_to_send[0], labels[0])
        # Return only the selected label
        return {"status": "success", "labels": [labels[0]]}
# ---------------------------
# Main Execution (Interactive Mode)
# ---------------------------
if __name__ == '__main__':
    # In interactive mode, you can supply a shipment id as a command-line argument
    if len(sys.argv) > 1:
        shipment_id = sys.argv[1]
    else:
        shipment_id = input("Enter shipment id: ")

    result = process_shipment(shipment_id, interactive=True)
    if result["status"] == "needs_input":
        print("The following user inputs are required before a label can be created:")
        for field in result["missing_fields"]:
            print(f"Product: {field['product_title']} (ASIN: {field['asin']}) - Missing {field['field']}: {field['prompt']}")
    elif result["status"] == "success":
        print("Shipment order(s) created successfully. Label files:")
        for label in result["labels"]:
            print(label)
    else:
        print("Error:", result.get("message"))
