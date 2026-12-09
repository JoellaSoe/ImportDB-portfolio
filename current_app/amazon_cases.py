"""Amazon case identities, product lookup, and IMAP backfill."""

import re

from db import execute_insert, execute_query, fetch_all, fetch_one


CASE_ID_NUM_RE = re.compile(r"(?i)\bcase\s*id\s*[:#]?\s*(\d{6,})\b|\[\s*case\s*(\d{6,})\s*\]|\bcase\s+(\d{6,})\b")


CASE_ID_DASH_RE = re.compile(r"\b\d{3}-\d{7}-\d{7}\b")


def get_or_create_case(amazon_case_id: str | None, title: str | None, marketplace: str | None) -> int:
    """
    Returns internal cases.id
    """
    if amazon_case_id:
        row = fetch_one("SELECT id FROM cases WHERE amazon_case_id = %s", (amazon_case_id,))
        if row:
            # Update last activity
            execute_query(
                "UPDATE cases SET last_activity_at = NOW(), marketplace = COALESCE(marketplace, %s) WHERE id = %s",
                (marketplace, row["id"]),
            )
            return row["id"]

    # Create new case (amazon_case_id can be NULL if you later want manual cases)
    case_id = execute_insert(
        """
        INSERT INTO cases (amazon_case_id, title, marketplace, last_activity_at)
        VALUES (%s, %s, %s, NOW())
        """,
        (amazon_case_id, (title or "")[:255] if title else None, marketplace),
    )
    return case_id


def link_email_to_case(case_pk: int, message_uid: int, linked_by: str = "auto") -> None:
    execute_query(
        """
        INSERT IGNORE INTO case_emails (case_id, message_uid, linked_by)
        VALUES (%s, %s, %s)
        """,
        (case_pk, message_uid, linked_by),
    )
    execute_query("UPDATE cases SET last_activity_at = NOW() WHERE id = %s", (case_pk,))


def add_identity(case_pk: int, identity_type: str, identity_value: str, source: str = "manual") -> None:
    identity_type = identity_type.upper().strip()
    identity_value = identity_value.strip()
    if not identity_value:
        return
    execute_query(
        """
        INSERT IGNORE INTO case_identities (case_id, identity_type, identity_value, source)
        VALUES (%s, %s, %s, %s)
        """,
        (case_pk, identity_type, identity_value, source),
    )


def get_case_products(case_pk: int):
    """
    Returns a list of ProductInfo rows linked by ASIN or GTIN(case_identities).
    Prefers ASIN matches; falls back to GTIN/Barcode.
    """
    ids = fetch_all(
        """
        SELECT identity_type, identity_value
        FROM case_identities
        WHERE case_id = %s
          AND identity_type IN ('ASIN', 'GTIN')
        """,
        (case_pk,),
    )

    asins = [r["identity_value"] for r in ids if r["identity_type"] == "ASIN"]
    gtins = [r["identity_value"] for r in ids if r["identity_type"] == "GTIN"]

    products = []

    # 1) Match by ASIN (preferred)
    for asin in asins:
        p = fetch_one(
            """
            SELECT idProductInfo, ProductTitle, ASIN, Barcode, Image
            FROM ProductInfo
            WHERE ASIN = %s
            LIMIT 1
            """,
            (asin,),
        )
        if p:
            products.append(p)

    # 2) Match by GTIN/Barcode
    for gtin in gtins:
        p = fetch_one(
            """
            SELECT idProductInfo, ProductTitle, ASIN, Barcode, Image
            FROM ProductInfo
            WHERE Barcode = %s
            LIMIT 1
            """,
            (gtin,),
        )
        if p:
            products.append(p)

    # De-dupe by idProductInfo
    seen = set()
    out = []
    for p in products:
        pid = p["idProductInfo"]
        if pid in seen:
            continue
        seen.add(pid)
        out.append(p)

    return out


def _extract_case_id_from_text(text: str | None) -> str | None:
    if not text:
        return None
    m = CASE_ID_NUM_RE.search(text)
    if m:
        for g in m.groups():
            if g:
                return g
    m2 = CASE_ID_DASH_RE.search(text)
    if m2:
        return m2.group(0)
    return None


def backfill_cases_from_imap_messages(limit: int = 2000) -> int:
    """
    Scans existing imap_messages and creates/links cases when it can find a Case ID
    in subject/body_text. Safe to run multiple times (uses INSERT IGNORE).
    """
    rows = fetch_all(
        """
        SELECT uid, subject, marketplace, case_id, body_text
        FROM imap_messages
        ORDER BY received_at DESC
        LIMIT %s
        """,
        (limit,),
    )

    created_or_linked = 0

    for r in rows:
        uid = r["uid"]
        subject = r.get("subject") or ""
        marketplace = r.get("marketplace")

        # Prefer already-parsed case_id, else extract from subject/body_text
        cid = r.get("case_id")
        if not cid:
            cid = _extract_case_id_from_text(subject) or _extract_case_id_from_text(r.get("body_text") or "")

        if not cid:
            continue

        # Persist back to imap_messages.case_id so future work is easier
        execute_query(
            "UPDATE imap_messages SET case_id = %s WHERE uid = %s AND (case_id IS NULL OR case_id = '')",
            (cid, uid),
        )

        # Create case row if needed
        execute_query(
            """
            INSERT IGNORE INTO cases (amazon_case_id, title, marketplace, last_activity_at)
            VALUES (%s, %s, %s, NOW())
            """,
            (cid, (subject or "")[:255] if subject else None, marketplace),
        )

        case_row = fetch_one("SELECT id FROM cases WHERE amazon_case_id = %s", (cid,))
        if not case_row:
            continue

        # Link email to case
        execute_query(
            """
            INSERT IGNORE INTO case_emails (case_id, message_uid, linked_by)
            VALUES (%s, %s, 'auto')
            """,
            (case_row["id"], uid),
        )

        execute_query("UPDATE cases SET last_activity_at = NOW() WHERE id = %s", (case_row["id"],))
        created_or_linked += 1

    return created_or_linked
