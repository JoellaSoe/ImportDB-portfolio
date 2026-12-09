"""Issue tracking, correspondence, and document workflow endpoints."""

import json
import logging
import os

from flask import flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from openai import OpenAI, OpenAIError, RateLimitError

from amazon_marketplaces import MARKETPLACES, marketplace_labels_from_csv
from db import execute_query, fetch_all, fetch_one, get_db
from issue_activity import save_issue_activity
from issue_workflow import (
    ISSUE_PRIORITIES, ISSUE_STATUSES, ISSUE_STATUS_LABELS, ISSUE_TYPES, ISSUE_TYPE_LABELS,
    UNSOLVABLE_REASONS, auto_progress_issue_if_documents_ready, auto_update_issue_status_from_amazon_reply,
    get_issue_case_emails, marketplace_required_docs_available, refresh_issue_document_availability,
)
from roles import ROLE_ADMIN
from web_access import role_required_minimum


def openai_client():
    return OpenAI(api_key=os.getenv("OPENAI_API_KEY"))


@login_required
@role_required_minimum(ROLE_ADMIN)
def issue_translate_email(issue_id, message_uid):
    email = fetch_one("""
        SELECT uid, subject, sender, body_text
        FROM imap_messages
        WHERE uid = %s
    """, (message_uid,))

    if not email:
        flash("Email not found.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    text = email.get("body_text") or ""
    if not text.strip():
        flash("Email has no text body.", "warning")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    client = openai_client()
    prompt = f"""
        Translate this Amazon email to clear English.
        Keep important case IDs, ASINs, SKUs, dates and requirements unchanged.

        Subject: {email.get("subject") or ""}

        Email:
        {text}
    """
    try:
        response = client.responses.create(
            model="gpt-5.4-mini",
            input=prompt
        )
    except RateLimitError as e:
        logging.exception("OpenAI quota/rate error")
        flash("OpenAI API quota is unavailable. Check API billing, credits, project limits, or monthly budget.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))
    except OpenAIError as e:
        logging.exception("OpenAI API error")
        flash(f"OpenAI API error: {e}", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    translation = response.output_text.strip()

    execute_query("""
        UPDATE imap_messages
        SET ai_translation = %s,
            ai_processed_at = NOW()
        WHERE uid = %s
    """, (translation, message_uid))

    execute_query("""
        INSERT INTO issue_comments (issue_id, user_id, comment_text, created_at)
        VALUES (%s, %s, %s, NOW())
    """, (
        issue_id,
        current_user.id,
        f"AI translation added for Amazon email UID {message_uid}."
    ))

    flash("Email translated.", "success")
    return redirect(url_for("issue_detail", issue_id=issue_id))


@login_required
@role_required_minimum(ROLE_ADMIN)
def issue_suggest_email_response(issue_id, message_uid):
    issue = fetch_one("""
        SELECT issue_id, title, description, status, next_action, amazon_case_id
        FROM issues
        WHERE issue_id = %s
    """, (issue_id,))

    email = fetch_one("""
        SELECT uid, subject, sender, body_text, ai_translation
        FROM imap_messages
        WHERE uid = %s
    """, (message_uid,))

    if not issue or not email:
        flash("Issue or email not found.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    email_text = email.get("ai_translation") or email.get("body_text") or ""
    user_guidance = (request.form.get("reply_guidance") or "").strip()

    client = openai_client()
    prompt = f"""
        Write a professional reply to Amazon Seller Support.

        Rules:
        - Short and clear.
        - Polite but firm.
        - Do not invent documents or facts.
        - Mention the case ID if available.
        - Ask for human/manual review if Amazon misunderstood something.
        - Use English.

        Issue:
        Title: {issue.get("title") or ""}
        Description: {issue.get("description") or ""}
        Status: {issue.get("status") or ""}
        Next action: {issue.get("next_action") or ""}
        Amazon case ID: {issue.get("amazon_case_id") or ""}

        User guidance:
        {user_guidance or "No extra guidance provided."}

        Amazon email:
        Subject: {email.get("subject") or ""}
        {email_text}
    """
    try:
        response = client.responses.create(
            model="gpt-5.5",
            input=prompt
        )
    except RateLimitError as e:
        logging.exception("OpenAI quota/rate error")
        flash("OpenAI API quota is unavailable. Check API billing, credits, project limits, or monthly budget.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))
    except OpenAIError as e:
        logging.exception("OpenAI API error")
        flash(f"OpenAI API error: {e}", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    suggestion = response.output_text.strip()

    execute_query("""
        UPDATE imap_messages
        SET ai_suggested_response = %s,
            ai_processed_at = NOW()
        WHERE uid = %s
    """, (suggestion, message_uid))

    execute_query("""
        INSERT INTO issue_comments (issue_id, user_id, comment_text, created_at)
        VALUES (%s, %s, %s, NOW())
    """, (
        issue_id,
        current_user.id,
        f"AI suggested response added for Amazon email UID {message_uid}."
    ))

    flash("Suggested response created.", "success")
    return redirect(url_for("issue_detail", issue_id=issue_id))


@login_required
@role_required_minimum(ROLE_ADMIN)
def issues_list():
    status = (request.args.get("status") or "").strip()
    issue_type_values = [
        value.strip()
        for value in request.args.getlist("issue_type")
        if value.strip() in ISSUE_TYPES
    ]
    assigned_to_values = [
        value.strip()
        for value in request.args.getlist("assigned_to")
        if value.strip()
    ]
    worth_solving = (request.args.get("worth_solving") or "").strip()
    valid_marketplace_ids = {m["id"] for m in MARKETPLACES}
    marketplace_ids = [
        value.strip()
        for value in request.args.getlist("marketplace_id")
        if value.strip() in valid_marketplace_ids
    ]
    product_query = (request.args.get("product_query") or "").strip()
    unresolved_only = (request.args.get("unresolved_only") or "").strip()
    amazon_case_present = (request.args.get("amazon_case_present") or "").strip()
    sort = (request.args.get("sort") or "default").strip()

    issue_sort_options = [
        ("default", "Standaard"),
        ("updated_desc", "Meest recent bijgewerkt"),
        ("updated_asc", "Oudst bijgewerkt"),
        ("priority_desc", "Prioriteit hoog naar laag"),
        ("priority_asc", "Prioriteit laag naar hoog"),
        ("due_asc", "Deadline eerst"),
        ("due_desc", "Deadline laatst"),
        ("created_desc", "Nieuwst aangemaakt"),
        ("assigned_asc", "Toegewezen gebruiker"),
        ("status_asc", "Status"),
        ("type_asc", "Type"),
    ]
    issue_sort_sql = {
        "default": "i.worth_solving DESC, i.priority DESC, i.updated_at DESC",
        "updated_desc": "i.updated_at DESC, i.priority DESC",
        "updated_asc": "i.updated_at ASC, i.priority DESC",
        "priority_desc": "i.priority DESC, i.updated_at DESC",
        "priority_asc": "i.priority ASC, i.updated_at DESC",
        "due_asc": "i.due_date IS NULL ASC, i.due_date ASC, i.priority DESC",
        "due_desc": "i.due_date IS NULL ASC, i.due_date DESC, i.priority DESC",
        "created_desc": "i.created_at DESC, i.issue_id DESC",
        "assigned_asc": (
            "NULLIF(TRIM(u_assigned.username), '') IS NULL ASC, "
            "u_assigned.username ASC, i.priority DESC"
        ),
        "status_asc": "i.status ASC, i.priority DESC, i.updated_at DESC",
        "type_asc": "i.issue_type ASC, i.priority DESC, i.updated_at DESC",
    }
    if sort not in issue_sort_sql:
        sort = "default"

    where = []
    params = []

    if status:
        where.append("i.status = %s")
        params.append(status)

    if issue_type_values:
        where.append("i.issue_type IN (" + ", ".join(["%s"] * len(issue_type_values)) + ")")
        params.extend(issue_type_values)

    if assigned_to_values:
        assigned_user_ids = []
        include_unassigned = False
        for value in assigned_to_values:
            if value == "unassigned":
                include_unassigned = True
                continue
            try:
                assigned_user_ids.append(int(value))
            except (TypeError, ValueError):
                continue

        assigned_clauses = []
        if assigned_user_ids:
            assigned_clauses.append(
                "i.assigned_to IN (" + ", ".join(["%s"] * len(assigned_user_ids)) + ")"
            )
            params.extend(assigned_user_ids)
        if include_unassigned:
            assigned_clauses.append(
                "("
                "i.assigned_to IS NULL "
                "OR u_assigned.id IS NULL "
                "OR NULLIF(TRIM(u_assigned.username), '') IS NULL"
                ")"
            )
        if assigned_clauses:
            where.append("(" + " OR ".join(assigned_clauses) + ")")

    if worth_solving in ["0", "1"]:
        where.append("i.worth_solving = %s")
        params.append(int(worth_solving))

    if unresolved_only == "1":
        where.append("i.status NOT IN ('resolved', 'unsolvable')")

    if amazon_case_present == "yes":
        where.append("i.amazon_case_id IS NOT NULL AND i.amazon_case_id <> ''")
    elif amazon_case_present == "no":
        where.append("(i.amazon_case_id IS NULL OR i.amazon_case_id = '')")

    if marketplace_ids:
        where.append("""
            EXISTS (
                SELECT 1
                FROM issue_marketplaces im
                WHERE im.issue_id = i.issue_id
                  AND im.marketplace_id IN (""" + ", ".join(["%s"] * len(marketplace_ids)) + """)
            )
        """)
        params.extend(marketplace_ids)

    if product_query:
        where.append("""
            (
                p.ProductTitle LIKE %s
                OR CAST(i.idProductInfo AS CHAR) LIKE %s
                OR i.asin LIKE %s
                OR p.ASIN LIKE %s
                OR p.ASIN_US LIKE %s
                OR p.Barcode LIKE %s
                OR p.Modelnumber LIKE %s
            )
        """)
        product_like = f"%{product_query}%"
        params.extend([
            product_like,
            product_like,
            product_like,
            product_like,
            product_like,
            product_like,
            product_like,
        ])

    where_sql = ""
    if where:
        where_sql = "WHERE " + " AND ".join(where)

    issues = fetch_all(f"""
        SELECT
            i.issue_id,
            i.title,
            i.issue_type,
            i.status,
            i.priority,
            i.assigned_to,
            i.idProductInfo,
            i.asin,
            i.amazon_case_id,
            i.worth_solving,
            i.due_date,
            i.created_at,
            i.updated_at,
            aid.status AS ai_diagnosis_status,
            p.ProductTitle AS product_title,
            u_assigned.username AS assigned_to_name,
            GROUP_CONCAT(DISTINCT im.marketplace_id ORDER BY im.marketplace_id SEPARATOR ', ') AS marketplaces
        FROM issues i
        LEFT JOIN ProductInfo p
            ON p.idProductInfo = i.idProductInfo
        LEFT JOIN issue_marketplaces im
            ON im.issue_id = i.issue_id
        LEFT JOIN users u_assigned
            ON u_assigned.id = i.assigned_to
        LEFT JOIN issue_ai_diagnoses aid
            ON aid.issue_id = i.issue_id
        {where_sql}
        GROUP BY
            i.issue_id,
            i.title,
            i.issue_type,
            i.status,
            i.priority,
            i.assigned_to,
            i.idProductInfo,
            i.asin,
            i.amazon_case_id,
            i.worth_solving,
            i.due_date,
            i.created_at,
            i.updated_at,
            aid.status,
            p.ProductTitle,
            u_assigned.username
        ORDER BY {issue_sort_sql[sort]}
    """, tuple(params))

    for issue in issues or []:
        issue["marketplace_labels"] = marketplace_labels_from_csv(issue.get("marketplaces"))

    assignees = fetch_all("""
        SELECT DISTINCT
            i.assigned_to,
            u.username AS assigned_to_name
        FROM issues i
        JOIN users u ON u.id = i.assigned_to
        WHERE NULLIF(TRIM(u.username), '') IS NOT NULL
        ORDER BY u.username
    """)

    return render_template(
        "issues.html",
        issues=issues,
        issue_types=ISSUE_TYPES,
        issue_type_labels=ISSUE_TYPE_LABELS,
        issue_statuses=ISSUE_STATUSES,
        issue_status_labels=ISSUE_STATUS_LABELS,
        issue_priorities=ISSUE_PRIORITIES,
        issue_sort_options=issue_sort_options,
        assignees=assignees,
        marketplaces=MARKETPLACES,
        filters={
            "status": status,
            "issue_type": issue_type_values,
            "assigned_to": assigned_to_values,
            "worth_solving": worth_solving,
            "marketplace_id": marketplace_ids,
            "product_query": product_query,
            "unresolved_only": unresolved_only,
            "amazon_case_present": amazon_case_present,
            "sort": sort,
        },
    )


@login_required
@role_required_minimum(ROLE_ADMIN)
def issue_create():
    logging.info("issue_create reached method=%s form_keys=%s", request.method, sorted(request.form.keys()))
    product_query = (request.values.get("product_query") or "").strip()
    selected_product = None
    product_results = []

    if product_query:
        product_results = fetch_all("""
            SELECT idProductInfo, ASIN, ASIN_US, ProductTitle, Manufacturer, Barcode
            FROM active_products AS ProductInfo
            WHERE idProductInfo = %s
               OR ASIN = %s
               OR ASIN_US = %s
               OR Barcode = %s
               OR ProductTitle LIKE %s
            ORDER BY ProductTitle
            LIMIT 25
        """, (
            product_query if product_query.isdigit() else 0,
            product_query,
            product_query,
            product_query,
            f"%{product_query}%"
        ))

    if request.method == "POST" and "create_issue_submit" in request.form:
        idProductInfo = request.form.get("idProductInfo") or None

        selected_product = None
        if idProductInfo:
            selected_product = fetch_one("""
                SELECT idProductInfo, ASIN, ProductTitle
                FROM active_products AS ProductInfo
                WHERE idProductInfo = %s
            """, (idProductInfo,))

        issue_type = request.form.get("issue_type")
        status = request.form.get("status")

        try:
            priority = int(request.form.get("priority"))
        except (TypeError, ValueError):
            flash("Invalid priority.", "danger")
            return redirect(url_for("issue_create", product_query=product_query))

        if priority not in [1, 2, 3, 4]:
            flash("Invalid priority.", "danger")
            return redirect(url_for("issue_create", product_query=product_query))

        if issue_type not in ISSUE_TYPES:
            flash("Invalid issue type.", "danger")
            return redirect(url_for("issue_create", product_query=product_query))

        if status not in ISSUE_STATUSES:
            flash("Invalid status.", "danger")
            return redirect(url_for("issue_create", product_query=product_query))

        worth_solving = 1 if request.form.get("worth_solving") == "1" else 0
        selected_marketplace_ids = request.form.getlist("affected_marketplaces")
        applies_to_all_marketplaces = 1 if len(selected_marketplace_ids) == len(MARKETPLACES) else 0

        execute_query("""
            INSERT INTO issues (
                idProductInfo,
                asin,
                issue_type,
                title,
                description,
                status,
                priority,
                created_by,
                assigned_to,
                secondary_owner,
                next_action,
                next_action_by,
                amazon_case_id,
                escalation_case_id,
                amazon_deadline,
                due_date,
                worth_solving,
                applies_to_all_marketplaces,
                created_at,
                updated_at
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL, %s, %s, %s, NULL, NULL, NULL, %s, %s, NOW(), NOW()
            )
        """, (
            selected_product["idProductInfo"] if selected_product else None,
            selected_product["ASIN"] if selected_product else None,
            issue_type,
            request.form.get("title"),
            request.form.get("description"),
            status,
            priority,
            current_user.id,
            request.form.get("next_action") or None,
            request.form.get("next_action_by") or None,
            request.form.get("amazon_case_id") or None,
            worth_solving,
            applies_to_all_marketplaces,
        ))

        new_issue = fetch_one("""
            SELECT LAST_INSERT_ID() AS issue_id
        """)

        issue_id = new_issue["issue_id"]
        if selected_product:
            execute_query("""
                INSERT IGNORE INTO issue_documents (
                    issue_id,
                    cpc_required,
                    cpc_available,
                    us_test_report_required,
                    us_test_report_available,
                    eu_test_report_required,
                    eu_test_report_available,
                    doc_required,
                    doc_available,
                    images_required,
                    images_available,
                    missing_notes
                )
                VALUES (
                    %s,
                    0,
                    CASE WHEN EXISTS (
                        SELECT 1 FROM product_pdf_documents
                        WHERE idProductInfo = %s AND doc_type = 'cpc'
                    ) THEN 1 ELSE 0 END,
                    0,
                    CASE WHEN EXISTS (
                        SELECT 1 FROM product_pdf_documents
                        WHERE idProductInfo = %s AND doc_type = 'us_test_report'
                    ) THEN 1 ELSE 0 END,
                    0,
                    CASE WHEN EXISTS (
                        SELECT 1 FROM product_pdf_documents
                        WHERE idProductInfo = %s AND doc_type = 'eu_test_report'
                    ) THEN 1 ELSE 0 END,
                    0,
                    CASE WHEN EXISTS (
                        SELECT 1 FROM product_pdf_documents
                        WHERE idProductInfo = %s AND doc_type = 'ec_doc'
                    ) THEN 1 ELSE 0 END,
                    0,
                    CASE
                        WHEN COALESCE((SELECT Image FROM active_products AS ProductInfo WHERE idProductInfo = %s), '') <> ''
                        THEN 1 ELSE 0
                    END,
                    ''
                )
            """, (
                issue_id,
                selected_product["idProductInfo"],
                selected_product["idProductInfo"],
                selected_product["idProductInfo"],
                selected_product["idProductInfo"],
                selected_product["idProductInfo"],
            ))
        else:
            execute_query("""
                INSERT IGNORE INTO issue_documents (
                    issue_id,
                    cpc_required,
                    cpc_available,
                    us_test_report_required,
                    us_test_report_available,
                    eu_test_report_required,
                    eu_test_report_available,
                    doc_required,
                    doc_available,
                    images_required,
                    images_available,
                    missing_notes
                )
                VALUES (%s, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, '')
            """, (issue_id,))

        for mp in MARKETPLACES:
            if mp["id"] not in selected_marketplace_ids:
                continue

            execute_query("""
                INSERT INTO issue_marketplaces (
                    issue_id,
                    marketplace_id,
                    listing_active,
                    current_stock,
                    recent_sales_30d,
                    recent_sales_90d,
                    relevant,
                    created_at,
                    updated_at
                )
                VALUES (%s, %s, 0, 0, 0, 0, 1, NOW(), NOW())
            """, (
                issue_id,
                mp["id"],
            ))

        execute_query("""
            INSERT INTO issue_comments (
                issue_id,
                user_id,
                comment_text,
                created_at
            )
            VALUES (%s, %s, %s, NOW())
        """, (
            issue_id,
            current_user.username,
            "Issue created.",
        ))

        if status == "new":
            diagnosis_queued = execute_query("""
                INSERT IGNORE INTO issue_ai_diagnoses (
                    issue_id,
                    status,
                    source_updated_at,
                    created_at,
                    updated_at
                )
                SELECT issue_id, 'pending', updated_at, NOW(), NOW()
                FROM issues
                WHERE issue_id = %s
                  AND status = 'new'
                  AND assigned_to IS NULL
                  AND claimed_by IS NULL
            """, (issue_id,))
            if not diagnosis_queued:
                logging.error(
                    "Could not queue AI diagnosis for newly created issue_id=%s",
                    issue_id,
                )

        flash("Issue created successfully.", "success")
        return redirect(url_for("issues_list"))

    return render_template(
        "issue_create.html",
        product_query=product_query,
        product_results=product_results,
        issue_types=ISSUE_TYPES,
        issue_type_labels=ISSUE_TYPE_LABELS,
        issue_statuses=ISSUE_STATUSES,
        issue_status_labels=ISSUE_STATUS_LABELS,
        issue_priorities=ISSUE_PRIORITIES,
        marketplaces=MARKETPLACES,
    )


@login_required
@role_required_minimum(ROLE_ADMIN)
def issue_detail(issue_id):
    issue = fetch_one("""
        SELECT
            i.*,
            p.ProductTitle,
            p.Modelnumber,
            p.Manufacturer,
            p.Barcode,
            p.Image,
            p.ec_doc_pdf,
            p.us_test_report_pdf,
            p.eu_test_report_pdf,
            p.cpc_pdf,
            (
                SELECT pu.supplier_name
                FROM PurchaseDetails pd
                JOIN Purchases pu ON pu.purchase_id = pd.purchase_id
                WHERE pd.idProductInfo = p.idProductInfo
                  AND pu.supplier_name IS NOT NULL
                  AND TRIM(pu.supplier_name) <> ''
                ORDER BY pu.date_of_purchase DESC, pd.purchase_detail_id DESC
                LIMIT 1
            ) AS latest_supplier_name,
            assigned_user.username AS assigned_to_name,
            claimed_user.username AS claimed_by_name,
            creator_user.username AS created_by_name
        FROM issues i
        LEFT JOIN ProductInfo p ON p.idProductInfo = i.idProductInfo
        LEFT JOIN users assigned_user ON assigned_user.id = i.assigned_to
        LEFT JOIN users claimed_user ON claimed_user.id = i.claimed_by
        LEFT JOIN users creator_user ON creator_user.id = i.created_by
        WHERE i.issue_id = %s
    """, (issue_id,))

    if not issue:
        flash("Issue not found.", "warning")
        return redirect(url_for("issues_list"))

    case_emails = get_issue_case_emails(issue_id)
    auto_update_issue_status_from_amazon_reply(issue_id)

    issue = fetch_one("""
        SELECT
            i.*,
            p.ProductTitle,
            p.Modelnumber,
            p.Manufacturer,
            p.Barcode,
            p.Image,
            p.ec_doc_pdf,
            p.us_test_report_pdf,
            p.eu_test_report_pdf,
            p.cpc_pdf,
            (
                SELECT pu.supplier_name
                FROM PurchaseDetails pd
                JOIN Purchases pu ON pu.purchase_id = pd.purchase_id
                WHERE pd.idProductInfo = p.idProductInfo
                  AND pu.supplier_name IS NOT NULL
                  AND TRIM(pu.supplier_name) <> ''
                ORDER BY pu.date_of_purchase DESC, pd.purchase_detail_id DESC
                LIMIT 1
            ) AS latest_supplier_name,
            assigned_user.username AS assigned_to_name,
            claimed_user.username AS claimed_by_name,
            creator_user.username AS created_by_name
        FROM issues i
        LEFT JOIN ProductInfo p ON p.idProductInfo = i.idProductInfo
        LEFT JOIN users assigned_user ON assigned_user.id = i.assigned_to
        LEFT JOIN users claimed_user ON claimed_user.id = i.claimed_by
        LEFT JOIN users creator_user ON creator_user.id = i.created_by
        WHERE i.issue_id = %s
    """, (issue_id,))

    logging.info(
        "issue_detail: issue_id=%s amazon_case_id=%s status=%s updated_at=%s",
        issue_id,
        issue.get("amazon_case_id") if issue else None,
        issue.get("status") if issue else None,
        issue.get("updated_at") if issue else None,
    )

    case_emails = get_issue_case_emails(issue_id)

    logging.info(
        "issue_detail: issue_id=%s case_emails_count=%s",
        issue_id,
        len(case_emails or [])
    )

    users = fetch_all("""
        SELECT id, username
        FROM users
        ORDER BY username
    """)

    issue_marketplaces = fetch_all("""
        SELECT
            im.*,
            u.username AS next_action_by_name
        FROM issue_marketplaces im
        LEFT JOIN users u ON u.id = im.next_action_by
        WHERE im.issue_id = %s
        ORDER BY im.marketplace_id
    """, (issue_id,))

    marketplace_by_id = {m["id"]: m for m in MARKETPLACES}

    for row in issue_marketplaces:
        mp = marketplace_by_id.get(row["marketplace_id"], {})
        row["marketplace_code"] = mp.get("code", "")
        row["marketplace_country"] = mp.get("country", row["marketplace_id"])

    refresh_issue_document_availability(issue_id)

    documents = fetch_one("""
        SELECT *
        FROM issue_documents
        WHERE issue_id = %s
    """, (issue_id,))

    product_docs = []
    if issue.get("idProductInfo"):
        product_docs = fetch_all("""
            SELECT id, doc_type, filename, original_filename, is_primary, uploaded_at
            FROM product_pdf_documents
            WHERE idProductInfo = %s
            ORDER BY doc_type, is_primary DESC, uploaded_at DESC
        """, (issue["idProductInfo"],)) or []

    products_for_link = fetch_all("""
        SELECT idProductInfo, ASIN, ProductTitle, Modelnumber, Barcode
        FROM active_products
        ORDER BY ProductTitle ASC
    """) or []

    comments = fetch_all("""
        SELECT c.*, COALESCE(u.username, CAST(c.user_id AS CHAR)) AS user_name
        FROM issue_comments c
        LEFT JOIN users u ON u.id = c.user_id
        WHERE c.issue_id = %s
        ORDER BY c.created_at DESC
    """, (issue_id,)) or []

    history = fetch_all("""
        SELECT *
        FROM issue_history
        WHERE issue_id = %s
        ORDER BY created_at DESC
    """, (issue_id,)) or []

    ai_diagnosis = fetch_one("""
        SELECT
            status,
            model,
            diagnosis_json,
            diagnosis_text,
            error_message,
            attempt_count,
            started_at,
            completed_at,
            created_at,
            updated_at
        FROM issue_ai_diagnoses
        WHERE issue_id = %s
    """, (issue_id,))
    if ai_diagnosis and isinstance(ai_diagnosis.get("diagnosis_json"), str):
        try:
            ai_diagnosis["diagnosis_json"] = json.loads(
                ai_diagnosis["diagnosis_json"]
            )
        except (TypeError, ValueError):
            ai_diagnosis["diagnosis_json"] = None

    return render_template(
        "issue_detail.html",
        issue=issue,
        documents=documents,
        product_docs=product_docs,
        comments=comments,
        history=history,
        ai_diagnosis=ai_diagnosis,
        users=users,
        case_emails=case_emails,
        issue_marketplaces=issue_marketplaces,
        products_for_link=products_for_link,
        issue_types=ISSUE_TYPES,
        issue_type_labels=ISSUE_TYPE_LABELS,
        issue_statuses=ISSUE_STATUSES,
        issue_status_labels=ISSUE_STATUS_LABELS,
        unsolvable_reasons=UNSOLVABLE_REASONS,
        issue_priorities=ISSUE_PRIORITIES,
    )


@login_required
@role_required_minimum(ROLE_ADMIN)
def issue_claim(issue_id):
    execute_query("""
        UPDATE issues
        SET assigned_to = %s,
            claimed_by = %s,
            status = CASE WHEN status = 'new' THEN 'in_progress' ELSE status END,
            updated_at = NOW()
        WHERE issue_id = %s
    """, (
        current_user.id,
        current_user.id,
        issue_id
    ))

    execute_query("""
        INSERT INTO issue_comments (
            issue_id,
            user_id,
            comment_text,
            created_at
        )
        VALUES (%s, %s, %s, NOW())
    """, (
        issue_id,
        current_user.id,
        "Issue claimed."
    ))

    flash("Issue claimed.", "success")
    return redirect(url_for("issue_detail", issue_id=issue_id))


@login_required
@role_required_minimum(ROLE_ADMIN)
def issue_update(issue_id):
    issue_type = (request.form.get("issue_type") or "").strip()
    status = request.form.get("status")
    unsolvable_reason = (request.form.get("unsolvable_reason") or "").strip()
    allowed_unsolvable_reasons = {value for value, _label in UNSOLVABLE_REASONS}

    if issue_type not in ISSUE_TYPES:
        flash("Choose a valid issue type.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    if status == "unsolvable" and not unsolvable_reason:
        flash("Unsolvable reason is required when marking an issue as unsolvable.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    if status == "unsolvable" and unsolvable_reason not in allowed_unsolvable_reasons:
        flash("Choose a valid unsolvable reason.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    if status != "unsolvable":
        unsolvable_reason = ""

    try:
        priority = int(request.form.get("priority") or 0)
        next_action_by = int(request.form["next_action_by"]) if request.form.get("next_action_by") else None
        if status not in ISSUE_STATUSES or priority not in dict(ISSUE_PRIORITIES) or (next_action_by is not None and next_action_by < 1):
            raise ValueError("Invalid status, priority or next action owner")
    except (TypeError, ValueError):
        flash("Choose a valid status, priority and next action owner.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    values = dict(issue_type=issue_type, status=status, priority=priority,
                  next_action=request.form.get("next_action") or None,
                  next_action_by=next_action_by,
                  amazon_case_id=request.form.get("amazon_case_id") or None,
                  description=request.form.get("description") or None,
                  worth_solving=1 if request.form.get("worth_solving") == "1" else 0,
                  unsolvable_reason=unsolvable_reason or None)
    try:
        conn = get_db()
        if conn is None:
            raise RuntimeError("Database unavailable")
        changed = save_issue_activity(conn, issue_id, current_user.id, values=values,
                                      value_labels=dict(issue_type=ISSUE_TYPE_LABELS,
                                                        status=ISSUE_STATUS_LABELS,
                                                        priority=dict(ISSUE_PRIORITIES),
                                                        worth_solving={0: "Nee", 1: "Ja"},
                                                        unsolvable_reason=dict(UNSOLVABLE_REASONS)))
    except Exception:
        logging.exception("Failed to update issue %s and its timeline", issue_id)
        flash("Issue update failed. Please check the logs.", "danger")
    else:
        flash("Issue updated." if changed else "No changes to save.", "success" if changed else "info")
    return redirect(url_for("issue_detail", issue_id=issue_id))


@login_required
@role_required_minimum(ROLE_ADMIN)
def issue_handover(issue_id):
    issue = fetch_one("""
        SELECT issue_id, assigned_to
        FROM issues
        WHERE issue_id = %s
    """, (issue_id,))

    if not issue:
        flash("Issue not found.", "warning")
        return redirect(url_for("issues_list"))

    if issue.get("assigned_to") != current_user.id:
        flash("Only the current assignee can hand over this issue.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    target_user_id = request.form.get("assigned_to", type=int)
    note = (request.form.get("handover_note") or "").strip()

    if not target_user_id or target_user_id == current_user.id:
        flash("Choose another user to hand this issue over to.", "warning")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    target_user = fetch_one("""
        SELECT id, username
        FROM users
        WHERE id = %s
        LIMIT 1
    """, (target_user_id,))

    if not target_user:
        flash("Selected user was not found.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    execute_query("""
        UPDATE issues
        SET assigned_to = %s,
            status = CASE WHEN status = 'new' THEN 'in_progress' ELSE status END,
            updated_at = NOW()
        WHERE issue_id = %s
    """, (target_user["id"], issue_id))

    comment = f"Issue handed over from {current_user.username} to {target_user['username']}."
    if note:
        comment = f"{comment} Reason: {note}"

    execute_query("""
        INSERT INTO issue_comments (issue_id, user_id, comment_text, created_at)
        VALUES (%s, %s, %s, NOW())
    """, (issue_id, current_user.username, comment))

    flash(f"Issue handed over to {target_user['username']}.", "success")
    return redirect(url_for("issue_detail", issue_id=issue_id))


@login_required
@role_required_minimum(ROLE_ADMIN)
def issue_link_product(issue_id):
    issue = fetch_one("""
        SELECT issue_id, idProductInfo
        FROM issues
        WHERE issue_id = %s
    """, (issue_id,))

    if not issue:
        flash("Issue not found.", "warning")
        return redirect(url_for("issues_list"))

    selected_product_id = request.form.get("idProductInfo", type=int)

    execute_query("""
        INSERT IGNORE INTO issue_documents (
            issue_id,
            cpc_required,
            cpc_available,
            us_test_report_required,
            us_test_report_available,
            eu_test_report_required,
            eu_test_report_available,
            doc_required,
            doc_available,
            images_required,
            images_available,
            missing_notes
        )
        VALUES (%s, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, '')
    """, (issue_id,))

    if not selected_product_id:
        execute_query("""
            UPDATE issues
            SET idProductInfo = NULL,
                asin = NULL,
                updated_at = NOW()
            WHERE issue_id = %s
        """, (issue_id,))
        execute_query("""
            UPDATE issue_documents
            SET cpc_available = 0,
                us_test_report_available = 0,
                eu_test_report_available = 0,
                doc_available = 0,
                images_available = 0
            WHERE issue_id = %s
        """, (issue_id,))
        execute_query("""
            INSERT INTO issue_comments (issue_id, user_id, comment_text, created_at)
            VALUES (%s, %s, %s, NOW())
        """, (issue_id, current_user.username, "Product link cleared."))
        flash("Product link cleared.", "success")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    product = fetch_one("""
        SELECT idProductInfo, ASIN, ProductTitle
        FROM active_products AS ProductInfo
        WHERE idProductInfo = %s
        LIMIT 1
    """, (selected_product_id,))

    if not product:
        flash("Selected product was not found.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    execute_query("""
        UPDATE issues
        SET idProductInfo = %s,
            asin = %s,
            updated_at = NOW()
        WHERE issue_id = %s
    """, (product["idProductInfo"], product["ASIN"], issue_id))

    refresh_issue_document_availability(issue_id)

    execute_query("""
        INSERT INTO issue_comments (issue_id, user_id, comment_text, created_at)
        VALUES (%s, %s, %s, NOW())
    """, (
        issue_id,
        current_user.username,
        f"Linked product: {product['ProductTitle'] or product['idProductInfo']}.",
    ))

    flash("Product linked to issue.", "success")
    return redirect(url_for("issue_detail", issue_id=issue_id))


@login_required
@role_required_minimum(ROLE_ADMIN)
def issue_add_comment(issue_id):
    comment_text = (request.form.get("comment_text") or "").strip()

    if comment_text:
        try:
            conn = get_db()
            if conn is None:
                raise RuntimeError("Database unavailable")
            save_issue_activity(conn, issue_id, current_user.id, comment=comment_text)
        except Exception:
            logging.exception("Failed to add comment to issue %s", issue_id)
            flash("Comment could not be saved. Please try again.", "danger")

    return redirect(url_for("issue_detail", issue_id=issue_id))


@login_required
@role_required_minimum(ROLE_ADMIN)
def issue_update_documents(issue_id):
    execute_query("""
        UPDATE issue_documents
        SET
            cpc_required = %s,
            us_test_report_required = %s,
            eu_test_report_required = %s,
            doc_required = %s,
            images_required = %s,
            missing_notes = %s
        WHERE issue_id = %s
    """, (
        1 if request.form.get("cpc_required") else 0,
        1 if request.form.get("us_test_report_required") else 0,
        1 if request.form.get("eu_test_report_required") else 0,
        1 if request.form.get("doc_required") else 0,
        1 if request.form.get("images_required") else 0,
        request.form.get("missing_notes") or "",
        issue_id,
    ))
    auto_progress_issue_if_documents_ready(issue_id)

    execute_query("""
        INSERT INTO issue_comments (issue_id, user_id, comment_text, created_at)
        VALUES (%s, %s, %s, NOW())
    """, (issue_id, current_user.username, "Document requirements updated."))

    return redirect(url_for("issue_detail", issue_id=issue_id))


@login_required
@role_required_minimum(ROLE_ADMIN)
def issue_marketplace_update(issue_id, marketplace_row_id):
    status = request.form.get("status")
    if status not in ISSUE_STATUSES:
        flash("Invalid marketplace status.", "danger")
        return redirect(url_for("issue_detail", issue_id=issue_id))

    next_action_by = request.form.get("next_action_by") or None

    execute_query("""
        UPDATE issue_marketplaces
        SET status = %s,
            amazon_case_id = %s,
            next_action = %s,
            next_action_by = %s,
            waiting_until = %s,
            cpc_required = %s,
            us_test_report_required = %s,
            eu_test_report_required = %s,
            doc_required = %s,
            images_required = %s,
            missing_notes = %s,
            updated_at = NOW()
        WHERE id = %s
          AND issue_id = %s
    """, (
        status,
        request.form.get("amazon_case_id") or None,
        request.form.get("next_action") or None,
        next_action_by,
        request.form.get("waiting_until") or None,
        1 if request.form.get("cpc_required") == "1" else 0,
        1 if request.form.get("us_test_report_required") == "1" else 0,
        1 if request.form.get("eu_test_report_required") == "1" else 0,
        1 if request.form.get("doc_required") == "1" else 0,
        1 if request.form.get("images_required") == "1" else 0,
        request.form.get("missing_notes") or None,
        marketplace_row_id,
        issue_id,
    ))

    if marketplace_required_docs_available(marketplace_row_id):
        execute_query("""
            UPDATE issue_marketplaces
            SET status = 'in_progress',
                updated_at = NOW()
            WHERE id = %s
            AND status = 'waiting_for_documents'
        """, (marketplace_row_id,))

    execute_query("""
        UPDATE issue_documents d
        SET
            d.cpc_required = (
                SELECT COALESCE(MAX(cpc_required), 0)
                FROM issue_marketplaces
                WHERE issue_id = %s
            ),
            d.us_test_report_required = (
                SELECT COALESCE(MAX(us_test_report_required), 0)
                FROM issue_marketplaces
                WHERE issue_id = %s
            ),
            d.eu_test_report_required = (
                SELECT COALESCE(MAX(eu_test_report_required), 0)
                FROM issue_marketplaces
                WHERE issue_id = %s
            ),
            d.doc_required = (
                SELECT COALESCE(MAX(doc_required), 0)
                FROM issue_marketplaces
                WHERE issue_id = %s
            ),
            d.images_required = (
                SELECT COALESCE(MAX(images_required), 0)
                FROM issue_marketplaces
                WHERE issue_id = %s
            )
        WHERE d.issue_id = %s
    """, (
        issue_id,
        issue_id,
        issue_id,
        issue_id,
        issue_id,
        issue_id,
    ))

    execute_query("""
        INSERT INTO issue_comments (issue_id, user_id, comment_text, created_at)
        VALUES (%s, %s, %s, NOW())
    """, (
        issue_id,
        current_user.id,
        "Marketplace case updated.",
    ))

    flash("Marketplace case updated.", "success")
    return redirect(url_for("issue_detail", issue_id=issue_id))
