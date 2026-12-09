"""Restricted Amazon inbox and case-management endpoints."""

import logging
import os

from flask import abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import login_required

from amazon_cases import add_identity, backfill_cases_from_imap_messages, get_case_products
from db import execute_query, fetch_all, fetch_one
from imap_sync import sync_gmail_imap
from security import pii_access_required


@login_required
@pii_access_required
def amazon_inbox():
    do_sync = request.args.get("sync", "1") == "1"
    q = (request.args.get("q") or "").strip()
    mkt = (request.args.get("mkt") or "").strip().upper()

    inserted = 0
    if do_sync:
        try:
            gmail_label = current_app.config.get("GMAIL_LABEL", os.getenv("GMAIL_LABEL", "Amazon"))
            inserted = sync_gmail_imap(folder="INBOX", gmail_label=gmail_label, limit=500)
            if inserted:
                flash(f"Synced {inserted} new Amazon emails.", "success")
        except Exception as e:
            flash(f"Sync failed: {e}", "error")

    params = []
    where = []

    if q:
        where.append("(subject LIKE %s OR sender LIKE %s OR snippet LIKE %s OR asin LIKE %s OR case_id LIKE %s)")
        like = f"%{q}%"
        params.extend([like, like, like, like, like])

    if mkt in {"US", "UK", "EU"}:
        where.append("marketplace = %s")
        params.append(mkt)

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    rows = fetch_all(
        f"""
        SELECT received_at, marketplace, asin, case_id, sender, subject, snippet
        FROM imap_messages
        {where_sql}
        ORDER BY received_at DESC
        LIMIT 200
        """,
        tuple(params) if params else None,
    )

    return render_template("amazon_inbox.html", rows=rows, q=q, mkt=mkt, do_sync=do_sync)


@login_required
@pii_access_required
def amazon_cases():
    row = fetch_one("SELECT DATABASE() AS db")
    logging.info(f"/amazon/cases using DB: {row['db']}")
    row2 = fetch_one("SELECT COUNT(*) AS c FROM cases")
    logging.info(f"cases count: {row2['c']}")
    status = (request.args.get("status") or "").strip()
    q = (request.args.get("q") or "").strip()

    params = []
    where = []

    if status:
        where.append("c.status = %s")
        params.append(status)

    if q:
        like = f"%{q}%"
        where.append("""
          (
            c.amazon_case_id LIKE %s OR
            c.title LIKE %s OR
            EXISTS (
              SELECT 1 FROM case_identities ci
              WHERE ci.case_id = c.id AND ci.identity_value LIKE %s
            )
          )
        """)
        params.extend([like, like, like])

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    rows = fetch_all(
        f"""
        SELECT
        c.id,
        c.amazon_case_id,
        c.status,
        c.marketplace,
        c.last_activity_at,

        (SELECT GROUP_CONCAT(CONCAT(ci.identity_type, ':', ci.identity_value) SEPARATOR ' | ')
        FROM case_identities ci
        WHERE ci.case_id = c.id) AS identities,

        COALESCE(
            -- 1) ASIN -> ProductInfo
            (SELECT p.ProductTitle
            FROM case_identities ci
            JOIN ProductInfo p ON p.ASIN = ci.identity_value
            WHERE ci.case_id = c.id AND ci.identity_type = 'ASIN'
            LIMIT 1),

            -- 2) GTIN -> ProductInfo (Barcode)
            (SELECT p.ProductTitle
            FROM case_identities ci
            JOIN ProductInfo p ON p.Barcode = ci.identity_value
            WHERE ci.case_id = c.id AND ci.identity_type = 'GTIN'
            LIMIT 1),

            -- 3) SKU -> skus -> asin -> ProductInfo
            (SELECT p.ProductTitle
            FROM case_identities ci
            JOIN skus s ON s.seller_sku = ci.identity_value
            JOIN ProductInfo p ON p.ASIN = s.asin
            WHERE ci.case_id = c.id AND ci.identity_type = 'SKU'
            LIMIT 1),

            c.title
        ) AS display_title,

        COALESCE(
            (SELECT p.idProductInfo
            FROM case_identities ci
            JOIN ProductInfo p ON p.ASIN = ci.identity_value
            WHERE ci.case_id = c.id AND ci.identity_type = 'ASIN'
            LIMIT 1),

            (SELECT p.idProductInfo
            FROM case_identities ci
            JOIN ProductInfo p ON p.Barcode = ci.identity_value
            WHERE ci.case_id = c.id AND ci.identity_type = 'GTIN'
            LIMIT 1),

            (SELECT p.idProductInfo
            FROM case_identities ci
            JOIN skus s ON s.seller_sku = ci.identity_value
            JOIN ProductInfo p ON p.ASIN = s.asin
            WHERE ci.case_id = c.id AND ci.identity_type = 'SKU'
            LIMIT 1)
        ) AS product_id,

        COALESCE(
            (SELECT p.Image
            FROM case_identities ci
            JOIN ProductInfo p ON p.ASIN = ci.identity_value
            WHERE ci.case_id = c.id AND ci.identity_type = 'ASIN'
            LIMIT 1),

            (SELECT p.Image
            FROM case_identities ci
            JOIN ProductInfo p ON p.Barcode = ci.identity_value
            WHERE ci.case_id = c.id AND ci.identity_type = 'GTIN'
            LIMIT 1),

            (SELECT p.Image
            FROM case_identities ci
            JOIN skus s ON s.seller_sku = ci.identity_value
            JOIN ProductInfo p ON p.ASIN = s.asin
            WHERE ci.case_id = c.id AND ci.identity_type = 'SKU'
            LIMIT 1)
        ) AS product_image

        FROM cases c
        {where_sql}
        ORDER BY FIELD(c.status, 'open', 'waiting_amazon', 'snoozed', 'resolved'),
                c.last_activity_at DESC
        LIMIT 300
        """,
        tuple(params) if params else None,
    )

    return render_template("amazon_cases.html", rows=rows, status=status, q=q)


@login_required
@pii_access_required
def amazon_case_detail(case_pk: int):
    # Add note
    if request.method == "POST":
        action = (request.form.get("action") or "").strip()

        if action == "add_note":
            note = (request.form.get("note") or "").strip()
            if note:
                execute_query(
                    "INSERT INTO case_notes (case_id, note) VALUES (%s, %s)",
                    (case_pk, note),
                )
                execute_query("UPDATE cases SET last_activity_at = NOW() WHERE id = %s", (case_pk,))
                flash("Note added.", "success")

        elif action == "add_identity":
            identity_type = (request.form.get("identity_type") or "").strip().upper()
            identity_value = (request.form.get("identity_value") or "").strip()

            if identity_type in {"ASIN", "SKU", "FNSKU", "GTIN"} and identity_value:
                add_identity(case_pk, identity_type, identity_value, source="manual")
                flash("Identifier added.", "success")
            else:
                flash("Invalid identifier type or empty value.", "error")

        elif action == "set_status":
            new_status = (request.form.get("status") or "").strip()
            if new_status in {"open", "waiting_amazon", "resolved", "snoozed"}:
                execute_query("UPDATE cases SET status = %s WHERE id = %s", (new_status, case_pk))
                flash("Status updated.", "success")

        return redirect(url_for("amazon_case_detail", case_pk=case_pk))

    case_row = fetch_one(
        "SELECT id, amazon_case_id, title, status, marketplace, last_activity_at FROM cases WHERE id = %s",
        (case_pk,),
    )
    if not case_row:
        abort(404)

    identities = fetch_all(
        """
        SELECT identity_type, identity_value, source, created_at
        FROM case_identities
        WHERE case_id = %s
        ORDER BY identity_type, identity_value
        """,
        (case_pk,),
    )

    notes = fetch_all(
        """
        SELECT note, created_at
        FROM case_notes
        WHERE case_id = %s
        ORDER BY created_at DESC
        """,
        (case_pk,),
    )

    emails = fetch_all(
        """
        SELECT m.uid, m.received_at, m.sender, m.subject, m.body_text, m.body_html,
               m.marketplace, m.asin, m.case_id, m.has_attachments
        FROM case_emails ce
        JOIN imap_messages m ON m.uid = ce.message_uid
        WHERE ce.case_id = %s
        ORDER BY m.received_at ASC
        """,
        (case_pk,),
    )
    products = get_case_products(case_pk)

    return render_template(
        "amazon_case_detail.html",
        case_row=case_row,
        identities=identities,
        notes=notes,
        emails=emails,
        products=products,
    )


@login_required
@pii_access_required
def amazon_cases_backfill():
    n = backfill_cases_from_imap_messages(limit=5000)
    flash(f"Backfill complete. Created/linked {n} case-email links.", "success")
    return redirect(url_for("amazon_cases"))
