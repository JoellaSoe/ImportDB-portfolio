"""Issue status, correspondence, and document availability."""

import logging

from db import execute_query, fetch_all, fetch_one
from product_files import product_has_uploaded_images


ISSUE_TYPES = ["compliance", "listing", "database", "account", "Test Rapport", "other"]


ISSUE_TYPE_LABELS = {
    "compliance": "Compliance",
    "listing": "Listing",
    "database": "Database",
    "account": "Account",
    "Test Rapport": "Test Rapport",
    "other": "Overig",
}


ISSUE_STATUSES = [
    "new",
    "waiting_for_documents",
    "waiting_for_amazon",
    "in_progress",
    "waiting_for_results",
    "resolved",
    "unsolvable",
]


ISSUE_STATUS_LABELS = {
    "new": "Nieuw",
    "waiting_for_documents": "Wacht op documenten",
    "waiting_for_amazon": "Wacht op Amazon",
    "in_progress": "In behandeling",
    "waiting_for_results": "Wacht op resultaat",
    "resolved": "Opgelost",
    "unsolvable": "Niet oplosbaar",
}


UNSOLVABLE_REASONS = [
    ("no_stock", "Geen voorraad"),
    ("no_supplier_docs", "Geen documenten van leverancier"),
    ("too_old_not_worth_effort", "Te oud / niet de moeite waard"),
    ("product_discontinued", "Product niet meer leverbaar"),
    ("amazon_rejected_permanently", "Amazon blijft weigeren"),
    ("unsafe_non_compliant", "Onveilig / niet compliant"),
    ("duplicate_issue", "Dubbele issue"),
]


ISSUE_PRIORITIES = [
    (1, "laag"),
    (2, "middel"),
    (3, "hoog"),
    (4, "kritiek"),
]


OPEN_ISSUE_STATUSES = [
    "new",
    "waiting_for_documents",
    "waiting_for_amazon",
    "in_progress",
    "waiting_for_results",
]


def get_issue_last_status_change_at(issue_id):
    logging.info("get_issue_last_status_change_at: issue_id=%s", issue_id)

    row = fetch_one("""
        SELECT MAX(created_at) AS last_status_change_at
        FROM issue_comments
        WHERE issue_id = %s
          AND (
            comment_text LIKE 'Status changed%%'
            OR comment_text LIKE 'Issue claimed%%'
            OR comment_text LIKE 'Status updated%%'
          )
    """, (issue_id,))

    logging.info("get_issue_last_status_change_at: row=%s", row)

    return row["last_status_change_at"] if row else None


def get_issue_case_emails(issue_id):
    logging.info("get_issue_case_emails: issue_id=%s", issue_id)

    issue = fetch_one("""
        SELECT issue_id, amazon_case_id
        FROM issues
        WHERE issue_id = %s
    """, (issue_id,))

    logging.info("get_issue_case_emails: issue=%s", issue)

    if not issue:
        return []

    amazon_case_id = (issue.get("amazon_case_id") or "").strip()

    if not amazon_case_id:
        logging.info("get_issue_case_emails: no amazon_case_id")
        return []

    last_status_change_at = get_issue_last_status_change_at(issue_id)

    logging.info(
        "get_issue_case_emails: amazon_case_id=%s last_status_change_at=%s",
        amazon_case_id,
        last_status_change_at
    )

    rows = fetch_all("""
        SELECT
            m.uid,
            m.received_at,
            m.sender,
            m.subject,
            m.body_text,
            m.ai_translation,
            m.ai_suggested_response,
            m.marketplace,
            m.case_id,
            CASE
                WHEN %s IS NOT NULL
                 AND m.received_at > %s
                 AND (
                    LOWER(m.sender) LIKE %s
                    OR LOWER(m.sender) LIKE %s
                    OR LOWER(m.sender) LIKE %s
                    OR LOWER(m.sender) LIKE %s
                    OR LOWER(m.sender) LIKE %s
                 )
                THEN 1
                ELSE 0
            END AS is_new_after_status_change
        FROM imap_messages m
        WHERE TRIM(m.case_id) = %s
        ORDER BY m.received_at DESC
        LIMIT 30
    """, (
        last_status_change_at,
        last_status_change_at,
        "%amazon%",
        "%seller-support%",
        "%sellingpartnersupport%",
        "%sellercentral%",
        "%amazon.com%",
        amazon_case_id,
    )) or []

    logging.info(
        "get_issue_case_emails: found %s emails for amazon_case_id=%s",
        len(rows),
        amazon_case_id
    )

    return rows


def auto_update_issue_status_from_amazon_reply(issue_id):
    issue = fetch_one("""
        SELECT issue_id, status, amazon_case_id
        FROM issues
        WHERE issue_id = %s
    """, (issue_id,))

    if not issue or not issue.get("amazon_case_id"):
        return

    if issue["status"] not in ["waiting_for_amazon", "waiting_for_results"]:
        return

    last_status_change_at = get_issue_last_status_change_at(issue_id)

    if not last_status_change_at:
        return

    reply = fetch_one("""
        SELECT uid, received_at, sender, subject
        FROM imap_messages
        WHERE case_id = %s
          AND received_at > %s
          AND (
              LOWER(sender) LIKE %s
              OR LOWER(sender) LIKE %s
              OR LOWER(sender) LIKE %s
              OR LOWER(sender) LIKE %s
              OR LOWER(sender) LIKE %s
          )
        ORDER BY received_at DESC
        LIMIT 1
    """, (
        issue["amazon_case_id"],
        last_status_change_at,
        "%amazon%",
        "%seller-support%",
        "%sellingpartnersupport%",
        "%sellercentral%",
        "%amazon.com%",
    ))

    if not reply:
        return

    execute_query("""
        UPDATE issues
        SET status = 'in_progress',
            updated_at = NOW()
        WHERE issue_id = %s
          AND status IN ('waiting_for_amazon', 'waiting_for_results')
    """, (issue_id,))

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
        "system",
        f"Status changed to in_progress because Amazon replied after the last status change. Email UID: {reply['uid']}"
    ))


def issue_required_docs_available(issue_id):
    docs = fetch_one("""
        SELECT
            cpc_required, cpc_available,
            us_test_report_required, us_test_report_available,
            eu_test_report_required, eu_test_report_available,
            doc_required, doc_available,
            images_required, images_available
        FROM issue_documents
        WHERE issue_id = %s
    """, (issue_id,))

    if not docs:
        return False

    checks = [
        ("cpc_required", "cpc_available"),
        ("us_test_report_required", "us_test_report_available"),
        ("eu_test_report_required", "eu_test_report_available"),
        ("doc_required", "doc_available"),
        ("images_required", "images_available"),
    ]

    for required_field, available_field in checks:
        if int(docs.get(required_field) or 0) == 1 and int(docs.get(available_field) or 0) != 1:
            return False

    return True


def auto_progress_issue_if_documents_ready(issue_id):
    if not issue_required_docs_available(issue_id):
        return

    execute_query("""
        UPDATE issues
        SET status = 'in_progress',
            updated_at = NOW()
        WHERE issue_id = %s
          AND status = 'waiting_for_documents'
    """, (issue_id,))


def marketplace_required_docs_available(marketplace_row_id):
    mp = fetch_one("""
        SELECT
            cpc_required, cpc_available,
            us_test_report_required, us_test_report_available,
            eu_test_report_required, eu_test_report_available,
            doc_required, doc_available,
            images_required, images_available
        FROM issue_marketplaces
        WHERE id = %s
    """, (marketplace_row_id,))

    if not mp:
        return False

    checks = [
        ("cpc_required", "cpc_available"),
        ("us_test_report_required", "us_test_report_available"),
        ("eu_test_report_required", "eu_test_report_available"),
        ("doc_required", "doc_available"),
        ("images_required", "images_available"),
    ]

    return all(
        int(mp.get(req) or 0) == 0 or int(mp.get(avail) or 0) == 1
        for req, avail in checks
    )


def refresh_issue_document_availability(issue_id):
    execute_query("""
        UPDATE issue_documents d
        JOIN issues i ON i.issue_id = d.issue_id
        SET
            d.cpc_available = CASE WHEN EXISTS (
                SELECT 1 FROM product_pdf_documents p
                WHERE p.idProductInfo = i.idProductInfo
                  AND p.doc_type = 'cpc'
            ) THEN 1 ELSE 0 END,

            d.us_test_report_available = CASE WHEN EXISTS (
                SELECT 1 FROM product_pdf_documents p
                WHERE p.idProductInfo = i.idProductInfo
                  AND p.doc_type = 'us_test_report'
            ) THEN 1 ELSE 0 END,

            d.eu_test_report_available = CASE WHEN EXISTS (
                SELECT 1 FROM product_pdf_documents p
                WHERE p.idProductInfo = i.idProductInfo
                  AND p.doc_type = 'eu_test_report'
            ) THEN 1 ELSE 0 END,

            d.doc_available = CASE WHEN EXISTS (
                SELECT 1 FROM product_pdf_documents p
                WHERE p.idProductInfo = i.idProductInfo
                  AND p.doc_type = 'ec_doc'
            ) THEN 1 ELSE 0 END

        WHERE d.issue_id = %s
          AND i.idProductInfo IS NOT NULL
    """, (issue_id,))

    execute_query("""
        UPDATE issues i
        JOIN issue_documents d ON d.issue_id = i.issue_id
        SET
            i.status = 'in_progress',
            i.updated_at = NOW()
        WHERE i.issue_id = %s
          AND i.status = 'waiting_for_documents'

          AND (
              d.cpc_required = 0
              OR d.cpc_available = 1
          )
          AND (
              d.us_test_report_required = 0
              OR d.us_test_report_available = 1
          )
          AND (
              d.eu_test_report_required = 0
              OR d.eu_test_report_available = 1
          )
          AND (
              d.doc_required = 0
              OR d.doc_available = 1
          )
          AND (
              d.images_required = 0
              OR d.images_available = 1
          )
    """, (issue_id,))

    execute_query("""
        UPDATE issue_marketplaces mp
        JOIN issue_documents d ON d.issue_id = mp.issue_id
        SET
            mp.status = 'in_progress',
            mp.updated_at = NOW()
        WHERE mp.issue_id = %s
        AND mp.status = 'waiting_for_documents'

        AND (
            mp.cpc_required = 0
            OR d.cpc_available = 1
        )
        AND (
            mp.us_test_report_required = 0
            OR d.us_test_report_available = 1
        )
        AND (
            mp.eu_test_report_required = 0
            OR d.eu_test_report_available = 1
        )
        AND (
            mp.doc_required = 0
            OR d.doc_available = 1
        )
        AND (
            mp.images_required = 0
            OR d.images_available = 1
        )
    """, (issue_id,))

    issue = fetch_one("""
        SELECT idProductInfo
        FROM issues
        WHERE issue_id = %s
    """, (issue_id,))

    images_available = product_has_uploaded_images(issue["idProductInfo"]) if issue else 0

    execute_query("""
        UPDATE issue_documents
        SET images_available = %s
        WHERE issue_id = %s
    """, (images_available, issue_id))
