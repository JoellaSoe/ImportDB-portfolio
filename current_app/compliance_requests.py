"""Supplier compliance requests and email delivery shared with purchasing."""

import logging
import os
import secrets

from flask_login import current_user

from db import execute_insert, execute_query, fetch_one
from email_utils import send_plain_email


COMPLIANCE_EMAIL_TEST_RECIPIENT = "contact-1@example.test"


COMPLIANCE_REQUEST_EXCLUDED_PURCHASE_IDS = {190}


def compliance_email_test_mode_enabled():
    return os.getenv("COMPLIANCE_EMAIL_TEST_MODE", "1").strip().lower() not in ("0", "false", "no", "off")


def is_compliance_purchase_excluded(purchase_id):
    try:
        return int(purchase_id) in COMPLIANCE_REQUEST_EXCLUDED_PURCHASE_IDS
    except (TypeError, ValueError):
        return False


def get_compliance_supplier_contact(supplier_name):
    supplier = (supplier_name or "").strip()
    if not supplier:
        return None

    return fetch_one("""
        SELECT
            canonical_supplier_name,
            supplier_alias,
            supplier_contact_person,
            recipient_email,
            recipient_label
        FROM compliance_supplier_contacts
        WHERE enabled = 1
          AND LOWER(TRIM(supplier_alias)) = LOWER(TRIM(%s))
        LIMIT 1
    """, (supplier,))


def compliance_request_exists(id_product_info, canonical_supplier_name):
    row = fetch_one("""
        SELECT id
        FROM compliance_document_requests
        WHERE idProductInfo = %s
          AND canonical_supplier_name = %s
        LIMIT 1
    """, (id_product_info, canonical_supplier_name))
    return bool(row)


def compliance_request_code(request_id):
    return f"ITC-{request_id}-{secrets.token_hex(3).upper()}"


def display_or_placeholder(value, placeholder):
    value = (value or "").strip()
    return value if value else placeholder


def build_compliance_request_email(product, request_code, contact=None):
    product_title = display_or_placeholder(product.get("ProductTitle"), "[missing product title]")
    asin = display_or_placeholder(product.get("ASIN"), "[missing ASIN]")
    modelnumber = display_or_placeholder(product.get("Modelnumber"), "[missing model number]")
    contact_name = ((contact or {}).get("supplier_contact_person") or "").strip()
    greeting = f"Hello {contact_name}," if contact_name else "Hello,"

    subject = f"IMPORTTOYS B.V. Compliance documents request [{request_code}] - {product_title} / {modelnumber}"
    body = f"""{greeting}

Product title: {product_title}

Model number: {modelnumber}
ASIN: {asin}

Could you please reply to this email with the available compliance documents for this product?
Documents such as CPC, Declaration of Conformity and EU/US test reports.

Thank you.

Importtoys
Request code (for internal automation systems): {request_code}
"""
    return subject, body


def format_supplier_recipient(contact):
    email = (contact.get("recipient_email") or "").strip()
    label = (contact.get("recipient_label") or "").strip()
    return f"{label} <{email}>" if label else email


def final_compliance_recipient(contact):
    if compliance_email_test_mode_enabled():
        return COMPLIANCE_EMAIL_TEST_RECIPIENT
    return format_supplier_recipient(contact)


def get_or_create_compliance_request(id_product_info, contact, source_type, source_id=None):
    row = fetch_one("""
        SELECT *
        FROM compliance_document_requests
        WHERE idProductInfo = %s
          AND canonical_supplier_name = %s
        LIMIT 1
    """, (id_product_info, contact["canonical_supplier_name"]))
    if row:
        if not row.get("request_code"):
            code = compliance_request_code(row["id"])
            execute_query(
                "UPDATE compliance_document_requests SET request_code = %s, updated_at = NOW() WHERE id = %s",
                (code, row["id"])
            )
            row["request_code"] = code
        return row

    recipient = final_compliance_recipient(contact)
    request_id = execute_insert("""
        INSERT INTO compliance_document_requests (
            idProductInfo,
            request_code,
            canonical_supplier_name,
            matched_supplier_alias,
            recipient_email,
            source_type,
            source_id,
            status,
            created_at,
            updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'draft', NOW(), NOW())
    """, (
        id_product_info,
        None,
        contact["canonical_supplier_name"],
        contact["supplier_alias"],
        recipient,
        source_type,
        source_id,
    ))
    if not request_id:
        return None

    code = compliance_request_code(request_id)
    execute_query(
        "UPDATE compliance_document_requests SET request_code = %s WHERE id = %s",
        (code, request_id)
    )
    return fetch_one("SELECT * FROM compliance_document_requests WHERE id = %s", (request_id,))


def has_successful_compliance_send(request_id):
    row = fetch_one("""
        SELECT id
        FROM compliance_request_sends
        WHERE request_id = %s
          AND status = 'sent'
        LIMIT 1
    """, (request_id,))
    return bool(row)


def send_compliance_document_request(id_product_info, contact, source_type, source_id=None, allow_resend=False):
    request_row = get_or_create_compliance_request(id_product_info, contact, source_type, source_id)
    if not request_row:
        return "failed", "Could not create compliance request.", None

    if not allow_resend and has_successful_compliance_send(request_row["id"]):
        return "skipped_duplicate", None, request_row

    product = fetch_one("""
        SELECT idProductInfo, ASIN, ProductTitle, Modelnumber
        FROM ProductInfo
        WHERE idProductInfo = %s
    """, (id_product_info,))
    if not product:
        return "skipped_missing_product", "Product not found for compliance request.", request_row

    modelnumber = (product.get("Modelnumber") or "").strip()
    if not modelnumber:
        return "missing_modelnumber", "Modelnumber is required for compliance document requests.", request_row

    subject, body = build_compliance_request_email(product, request_row["request_code"], contact)
    recipient = final_compliance_recipient(contact)
    sent_by = getattr(current_user, "username", None) if current_user and not current_user.is_anonymous else None

    try:
        message_id = send_plain_email(recipient, subject, body)
        execute_insert("""
            INSERT INTO compliance_request_sends (
                request_id, recipient_email, subject, body, status, message_id,
                source_type, source_id, sent_by, sent_at, created_at
            )
            VALUES (%s, %s, %s, %s, 'sent', %s, %s, %s, %s, NOW(), NOW())
        """, (
            request_row["id"], recipient, subject, body, message_id,
            source_type, source_id, sent_by
        ))
        execute_query("""
            UPDATE compliance_document_requests
            SET recipient_email = %s,
                status = 'sent',
                error_message = NULL,
                sent_at = NOW(),
                updated_at = NOW()
            WHERE id = %s
        """, (recipient, request_row["id"]))
        return "sent", None, request_row
    except Exception as exc:
        message = str(exc)
        logging.exception("Compliance document request email failed for product %s", id_product_info)
        execute_insert("""
            INSERT INTO compliance_request_sends (
                request_id, recipient_email, subject, body, status, error_message,
                source_type, source_id, sent_by, created_at
            )
            VALUES (%s, %s, %s, %s, 'failed', %s, %s, %s, %s, NOW())
        """, (
            request_row["id"], recipient, subject, body, message,
            source_type, source_id, sent_by
        ))
        execute_query("""
            UPDATE compliance_document_requests
            SET recipient_email = %s,
                status = 'failed',
                error_message = %s,
                updated_at = NOW()
            WHERE id = %s
        """, (recipient, message, request_row["id"]))
        return "failed", message, request_row


def send_compliance_document_request_if_needed(id_product_info, contact, source_id):
    return send_compliance_document_request(
        id_product_info,
        contact,
        "purchase_detail",
        source_id=source_id,
        allow_resend=False
    )
