"""Supplier compliance pages and attachment actions."""

import email
from io import BytesIO
import logging
import re

from flask import flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from compliance_requests import (
    COMPLIANCE_EMAIL_TEST_RECIPIENT, compliance_email_test_mode_enabled,
    get_compliance_supplier_contact, send_compliance_document_request,
)
from db import execute_insert, execute_query, fetch_all, fetch_one
from imap_sync import sync_compliance_imap
from product_files import (
    ALLOWED_IMAGE_EXTENSIONS, delete_product_pdf_file, product_has_uploaded_images,
    save_product_image_bytes, save_product_pdf_bytes,
)
from roles import ROLE_ADMIN
from web_access import role_required_minimum


COMPLIANCE_DOC_TYPES = {
    "ec_doc": "Declaration of Conformity",
    "us_test_report": "US Test Report",
    "eu_test_report": "EU Test Report",
    "cpc": "CPC",
}


COMPLIANCE_IMAGE_DOC_TYPE = "product_image"


COMPLIANCE_IMAGE_DOC_LABEL = "Product image"


def compliance_filter_params():
    return {
        "q": (request.args.get("q") or "").strip(),
        "supplier": (request.args.get("supplier") or "").strip(),
        "status": (request.args.get("status") or "").strip(),
        "reply": (request.args.get("reply") or "").strip(),
        "files": (request.args.get("files") or "").strip(),
    }


def get_compliance_request_rows(filters):
    where = []
    params = []

    if filters["q"]:
        where.append("""
            (
                p.ProductTitle LIKE %s
                OR p.Modelnumber LIKE %s
                OR p.ASIN LIKE %s
                OR r.request_code LIKE %s
            )
        """)
        like = f"%{filters['q']}%"
        params.extend([like, like, like, like])

    if filters["supplier"]:
        where.append("r.canonical_supplier_name = %s")
        params.append(filters["supplier"])

    if filters["status"]:
        where.append("r.status = %s")
        params.append(filters["status"])

    if filters["reply"] == "with_reply":
        where.append("COALESCE(email_counts.email_count, 0) > 0")
    elif filters["reply"] == "no_reply":
        where.append("COALESCE(email_counts.email_count, 0) = 0")

    if filters["files"] == "unclassified":
        where.append("COALESCE(file_counts.unclassified_count, 0) > 0")

    where_sql = "WHERE " + " AND ".join(where) if where else ""
    return fetch_all(f"""
        SELECT
            r.*,
            p.ProductTitle,
            p.ASIN,
            p.Modelnumber,
            COALESCE(send_counts.send_count, 0) AS send_count,
            COALESCE(email_counts.email_count, 0) AS email_count,
            COALESCE(file_counts.attachment_count, 0) AS attachment_count,
            COALESCE(file_counts.unclassified_count, 0) AS unclassified_count,
            COALESCE(file_counts.skipped_zip_count, 0) AS skipped_zip_count
        FROM compliance_document_requests r
        JOIN ProductInfo p ON p.idProductInfo = r.idProductInfo
        LEFT JOIN (
            SELECT request_id, COUNT(*) AS send_count
            FROM compliance_request_sends
            GROUP BY request_id
        ) send_counts ON send_counts.request_id = r.id
        LEFT JOIN (
            SELECT request_id, COUNT(*) AS email_count
            FROM compliance_request_emails
            GROUP BY request_id
        ) email_counts ON email_counts.request_id = r.id
        LEFT JOIN (
            SELECT
                request_id,
                COUNT(*) AS attachment_count,
                SUM(CASE WHEN status = 'received' THEN 1 ELSE 0 END) AS unclassified_count,
                SUM(CASE WHEN status = 'dismissed' AND content_type = 'application/zip' THEN 1 ELSE 0 END) AS skipped_zip_count
            FROM compliance_request_attachments
            GROUP BY request_id
        ) file_counts ON file_counts.request_id = r.id
        {where_sql}
        ORDER BY r.updated_at DESC, r.created_at DESC
        LIMIT 300
    """, tuple(params) if params else None)


def get_compliance_attachment_payload(queue_id):
    row = fetch_one("""
        SELECT
            a.*,
            m.raw_rfc822,
            r.idProductInfo
        FROM compliance_request_attachments a
        JOIN imap_messages m ON m.uid = a.message_uid
        JOIN compliance_document_requests r ON r.id = a.request_id
        WHERE a.id = %s
        LIMIT 1
    """, (queue_id,))
    if not row or not row.get("raw_rfc822"):
        return None, None, None, row

    msg = email.message_from_bytes(row["raw_rfc822"])
    target_filename = (row.get("filename") or "").strip()
    target_content_id = (row.get("content_id") or "").strip()

    for part in msg.walk():
        filename = part.get_filename()
        if filename:
            filename = filename.strip()
        content_id = (part.get("Content-ID") or "").strip("<>")
        disposition = (part.get("Content-Disposition") or "").lower()
        if "attachment" not in disposition and not filename:
            continue
        if target_filename and filename != target_filename:
            continue
        if target_content_id and content_id != target_content_id:
            continue
        data = part.get_payload(decode=True)
        if data:
            return data, filename or target_filename or "attachment", part.get_content_type(), row

    return None, None, None, row


def safe_download_filename(filename, fallback="attachment"):
    cleaned = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", str(filename or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or fallback


@login_required
@role_required_minimum(ROLE_ADMIN)
def compliance_requests():
    if request.args.get("sync") == "1":
        try:
            linked = sync_compliance_imap(folder="INBOX", limit=50)
            flash(f"Compliance email sync linked {linked} email(s).", "success")
        except Exception as exc:
            logging.exception("Compliance email sync failed")
            flash(f"Compliance email sync failed: {exc}", "error")

    filters = compliance_filter_params()
    rows = get_compliance_request_rows(filters)
    suppliers = fetch_all("""
        SELECT DISTINCT canonical_supplier_name
        FROM compliance_supplier_contacts
        WHERE enabled = 1
        ORDER BY canonical_supplier_name
    """)
    contacts = fetch_all("""
        SELECT supplier_alias, canonical_supplier_name, supplier_contact_person, recipient_email, recipient_label
        FROM compliance_supplier_contacts
        WHERE enabled = 1
        ORDER BY canonical_supplier_name, supplier_alias
    """)
    products_for_form = fetch_all("""
        SELECT idProductInfo, ASIN, ProductTitle, Modelnumber, Barcode
        FROM active_products
        ORDER BY ProductTitle ASC
    """)
    attachments = fetch_all("""
        SELECT
            a.*,
            r.request_code,
            r.canonical_supplier_name,
            r.idProductInfo,
            p.ProductTitle,
            p.ASIN,
            p.Modelnumber,
            m.received_at,
            m.sender,
            m.subject
        FROM compliance_request_attachments a
        JOIN compliance_document_requests r ON r.id = a.request_id
        JOIN ProductInfo p ON p.idProductInfo = r.idProductInfo
        JOIN imap_messages m ON m.uid = a.message_uid
        WHERE a.status = 'received'
        ORDER BY a.created_at DESC
        LIMIT 200
    """)
    for attachment in attachments:
        product_id = attachment.get("idProductInfo")
        attachment["has_uploaded_images"] = product_has_uploaded_images(product_id)

    emails = fetch_all("""
        SELECT
            ce.request_id,
            ce.match_type,
            m.uid,
            m.received_at,
            m.sender,
            m.subject,
            m.body_text,
            m.has_attachments,
            COALESCE(zip_counts.skipped_zip_count, 0) AS skipped_zip_count
        FROM compliance_request_emails ce
        JOIN imap_messages m ON m.uid = ce.message_uid
        LEFT JOIN (
            SELECT request_id, message_uid, COUNT(*) AS skipped_zip_count
            FROM compliance_request_attachments
            WHERE status = 'dismissed'
              AND content_type = 'application/zip'
            GROUP BY request_id, message_uid
        ) zip_counts
          ON zip_counts.request_id = ce.request_id
         AND zip_counts.message_uid = ce.message_uid
        ORDER BY m.received_at DESC, ce.matched_at DESC
        LIMIT 100
    """)

    return render_template(
        "compliance_requests.html",
        rows=rows,
        suppliers=suppliers,
        contacts=contacts,
        products_for_form=products_for_form,
        attachments=attachments,
        emails=emails,
        filters=filters,
        doc_types=COMPLIANCE_DOC_TYPES,
        image_doc_type=COMPLIANCE_IMAGE_DOC_TYPE,
        image_doc_label=COMPLIANCE_IMAGE_DOC_LABEL,
        test_mode=compliance_email_test_mode_enabled(),
        test_recipient=COMPLIANCE_EMAIL_TEST_RECIPIENT,
    )


@login_required
@role_required_minimum(ROLE_ADMIN)
def compliance_request_send():
    id_product_info = request.form.get("idProductInfo", type=int)
    supplier_alias = (request.form.get("supplier_alias") or "").strip()
    allow_resend = request.form.get("allow_resend") == "1"

    if not id_product_info or not supplier_alias:
        flash("Product ID and supplier are required.", "error")
        return redirect(url_for("compliance_requests"))

    contact = get_compliance_supplier_contact(supplier_alias)
    if not contact:
        flash("Supplier is not eligible for compliance requests.", "error")
        return redirect(url_for("compliance_requests"))

    result, error_message, _request_row = send_compliance_document_request(
        id_product_info,
        contact,
        "manual",
        source_id=None,
        allow_resend=allow_resend,
    )

    if result == "sent":
        if compliance_email_test_mode_enabled():
            flash(f"Compliance request sent in test mode to {COMPLIANCE_EMAIL_TEST_RECIPIENT}.", "success")
        else:
            flash(f"Compliance request sent to {contact['canonical_supplier_name']}.", "success")
    elif result == "missing_modelnumber":
        flash(error_message, "error")
    elif result == "skipped_duplicate":
        flash("This product/supplier already has a sent request. Use resend if you want another email.", "warning")
    elif result == "skipped_missing_product":
        flash(error_message, "error")
    else:
        flash(f"Compliance request failed: {error_message}", "error")

    return redirect(url_for("compliance_requests"))


@login_required
@role_required_minimum(ROLE_ADMIN)
def compliance_attachment_download(queue_id):
    data, filename, content_type, row = get_compliance_attachment_payload(queue_id)
    if not data:
        flash("Attachment content could not be found in the stored email.", "error")
        return redirect(url_for("compliance_requests"))

    return send_file(
        BytesIO(data),
        as_attachment=True,
        download_name=safe_download_filename(filename),
        mimetype=content_type or "application/octet-stream"
    )


@login_required
@role_required_minimum(ROLE_ADMIN)
def compliance_attachment_classify(queue_id):
    doc_type = (request.form.get("doc_type") or "").strip()

    if doc_type != COMPLIANCE_IMAGE_DOC_TYPE and doc_type not in COMPLIANCE_DOC_TYPES:
        flash("Invalid compliance document type.", "error")
        return redirect(url_for("compliance_requests"))

    data, filename, content_type, row = get_compliance_attachment_payload(queue_id)
    if not data or not row:
        flash("Attachment content could not be found in the stored email.", "error")
        return redirect(url_for("compliance_requests"))

    product_id = row["idProductInfo"]

    if doc_type == COMPLIANCE_IMAGE_DOC_TYPE:
        if not (content_type or "").lower().startswith("image/"):
            filename_ext = (filename or "").lower().rsplit(".", 1)[-1] if "." in (filename or "") else ""
            if filename_ext not in ALLOWED_IMAGE_EXTENSIONS:
                flash("Only image attachments can be added as product photos.", "error")
                return redirect(url_for("compliance_requests", files="unclassified"))

        try:
            saved_filename = save_product_image_bytes(data, filename, product_id, content_type)
            execute_query("""
                UPDATE compliance_request_attachments
                SET status = 'classified',
                    classified_doc_type = %s,
                    product_document_id = NULL,
                    classified_at = NOW(),
                    classified_by = %s
                WHERE id = %s
            """, (doc_type, getattr(current_user, "username", None), queue_id))

            flash(f"Compliance attachment added to product photos as {saved_filename}.", "success")
        except Exception as exc:
            logging.exception("Compliance image attachment classification failed")
            flash(f"Image classification failed: {exc}", "error")

        return redirect(url_for("compliance_requests", files="unclassified"))

    if not (filename or "").lower().endswith(".pdf") and content_type != "application/pdf":
        flash("Only PDF attachments can be promoted to product documents.", "error")
        return redirect(url_for("compliance_requests"))

    saved_filename, original_name = save_product_pdf_bytes(data, filename, product_id, doc_type)

    try:
        doc_id = execute_insert("""
            INSERT INTO product_pdf_documents (
                idProductInfo, doc_type, filename, original_filename, is_primary, uploaded_at
            )
            VALUES (%s, %s, %s, %s, 0, NOW())
        """, (product_id, doc_type, saved_filename, original_name))

        if not doc_id:
            delete_product_pdf_file(saved_filename)
            raise RuntimeError("Database insert failed for product document.")

        execute_query("""
            UPDATE compliance_request_attachments
            SET status = 'classified',
                classified_doc_type = %s,
                product_document_id = %s,
                classified_at = NOW(),
                classified_by = %s
            WHERE id = %s
        """, (doc_type, doc_id, getattr(current_user, "username", None), queue_id))

        flash("Compliance attachment classified and added to product documents.", "success")
    except Exception as exc:
        logging.exception("Compliance attachment classification failed")
        flash(f"Classification failed: {exc}", "error")

    return redirect(url_for("compliance_requests", files="unclassified"))


@login_required
@role_required_minimum(ROLE_ADMIN)
def compliance_attachment_dismiss(queue_id):
    updated = execute_query("""
        UPDATE compliance_request_attachments
        SET status = 'dismissed',
            classified_at = NOW(),
            classified_by = %s
        WHERE id = %s
          AND status = 'received'
    """, (getattr(current_user, "username", None), queue_id))

    if updated:
        flash("Attachment dismissed from the compliance queue.", "success")
    else:
        flash("Attachment could not be dismissed. It may already be classified or dismissed.", "warning")

    return redirect(url_for("compliance_requests", files="unclassified"))
