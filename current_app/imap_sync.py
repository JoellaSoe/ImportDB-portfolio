import os
import ssl
import imaplib
import email
import logging
import re
from email.header import decode_header
from email.utils import getaddresses
from email.utils import parsedate_to_datetime
from datetime import timezone

from flask import current_app

from db import fetch_one, fetch_all, execute_query, execute_insert

def get_or_create_case(amazon_case_id: str, title: str | None = None, marketplace: str | None = None) -> int:
    """
    Returns cases.id (internal PK). Creates the case if it doesn't exist yet.
    """
    row = fetch_one("SELECT id FROM cases WHERE amazon_case_id = %s", (amazon_case_id,))
    if row:
        # keep title if already set; fill marketplace if missing; update activity
        execute_query(
            """
            UPDATE cases
            SET last_activity_at = NOW(),
                marketplace = COALESCE(marketplace, %s),
                title = COALESCE(NULLIF(title, ''), %s)
            WHERE id = %s
            """,
            (marketplace, (title or "")[:255] if title else None, row["id"]),
        )
        return int(row["id"])

    case_id = execute_insert(
        """
        INSERT INTO cases (amazon_case_id, title, marketplace, status, last_activity_at)
        VALUES (%s, %s, %s, 'open', NOW())
        """,
        (amazon_case_id, (title or "")[:255] if title else None, marketplace),
    )
    return int(case_id)


def link_email_to_case(case_pk: int, message_uid: int, linked_by: str = "auto") -> None:
    """
    Links an email UID to a case.
    """
    execute_query(
        """
        INSERT IGNORE INTO case_emails (case_id, message_uid, linked_by)
        VALUES (%s, %s, %s)
        """,
        (case_pk, message_uid, linked_by),
    )
    execute_query("UPDATE cases SET last_activity_at = NOW() WHERE id = %s", (case_pk,))


def add_identity(case_pk: int, identity_type: str, identity_value: str, source: str = "manual") -> None:
    identity_type = (identity_type or "").strip().upper()
    identity_value = (identity_value or "").strip()

    if identity_type not in {"ASIN", "SKU", "FNSKU", "GTIN"} or not identity_value:
        return

    execute_query(
        """
        INSERT IGNORE INTO case_identities (case_id, identity_type, identity_value, source)
        VALUES (%s, %s, %s, %s)
        """,
        (case_pk, identity_type, identity_value, source),
    )

GTIN_CANDIDATE_RE = re.compile(r"\b\d{8,14}\b")
CASE_ID_RE = re.compile(
    r"(?ix)"
    r"(?:"
    r"\bcase\s*id\s*[:#]?\s*(\d{6,})"          # Case ID: 123456...
    r"|"
    r"\[\s*case\s*(\d{6,})\s*\]"               # [CASE 123456...]
    r"|"
    r"\bcase\s+(\d{6,})\b"                     # Case 123456...
    r"|"
    r"(\b\d{3}-\d{7}-\d{7}\b)"                 # 123-1234567-1234567
    r")"
)
ASIN_RE = re.compile(r"\bB0[0-9A-Z]{8}\b")
FNSKU_RE = re.compile(r"(?i)\bFNSKU\s*[:#]?\s*([A-Z0-9]{8,20})\b")
SKU_RE = re.compile(r"(?i)\b(?:seller\s*)?sku\s*[:#]?\s*([A-Z0-9._\-]{2,64})\b")

AMAZON_EMAIL_RE = re.compile(r"(?i)@amazon\.(com|co\.uk|de|fr|es|it|nl|se|pl|be)\b|@sellercentral\.amazon\.")

def _extract_gtins_from_text(text: str | None) -> list[str]:
    """
    Extracts numeric candidates (8–14 digits) and validates
    against ProductInfo.Barcode.
    """
    if not text:
        return []

    candidates = set(GTIN_CANDIDATE_RE.findall(text))
    if not candidates:
        return []

    valid = []

    for number in candidates:
        row = fetch_one(
            "SELECT 1 FROM ProductInfo WHERE Barcode = %s LIMIT 1",
            (number,),
        )
        if row:
            valid.append(number)

    return valid

def _looks_like_amazon_sender(sender_header: str | None, body_text: str | None) -> bool:
    """
    True if the email appears to be from Amazon (directly or via forwarded content).
    Works even when your sender is 'FW: ...' from internal accounts, by scanning body.
    """
    s = (sender_header or "")
    b = (body_text or "")

    if AMAZON_EMAIL_RE.search(s):
        return True

    # Forwarded emails often contain lines like:
    # "From: Name <contact-1@example.test>"
    # We'll scan a bit of body for amazon addresses.
    head = b[:5000]  # don't scan everything
    if AMAZON_EMAIL_RE.search(head):
        return True

    return False


def maybe_reopen_case(case_pk: int, sender_header: str | None, body_text: str | None) -> None:
    """
    If case is not open and Amazon responded, set it back to open.
    """
    if not _looks_like_amazon_sender(sender_header, body_text):
        return

    row = fetch_one("SELECT status FROM cases WHERE id = %s", (case_pk,))
    if not row:
        return

    if row["status"] in ("waiting_amazon", "snoozed", "resolved"):
        execute_query("UPDATE cases SET status = 'open' WHERE id = %s", (case_pk,))

def _cfg(name: str, default=None):
    v = current_app.config.get(name, os.getenv(name, default))
    if v is None or v == "":
        raise RuntimeError(f"Missing config/env var: {name}")
    return v


def _decode_header_value(value):
    if not value:
        return ""
    parts = decode_header(value)
    out = []
    for part, enc in parts:
        if isinstance(part, bytes):
            out.append(part.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(part)
    return "".join(out).strip()


def _normalize_ws(s: str) -> str:
    return " ".join((s or "").split())


def _html_to_text_very_basic(html: str) -> str:
    # Basic fallback (no external libs): remove tags crudely and normalize whitespace.
    # Good enough for search/parsing. For prettier rendering you can keep body_html.
    import re as _re
    t = _re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html or "")
    t = _re.sub(r"(?is)<br\s*/?>", "\n", t)
    t = _re.sub(r"(?is)</p\s*>", "\n", t)
    t = _re.sub(r"(?is)<.*?>", " ", t)
    return _normalize_ws(t)


def _extract_bodies_and_attachments(msg: email.message.Message):
    """
    Returns:
      body_text (str), body_html (str), attachments_meta (list[dict]), has_attachments (bool)
    """
    body_text_parts = []
    body_html_parts = []
    attachments = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            disp = (part.get("Content-Disposition") or "").lower()
            filename = part.get_filename()
            if filename:
                filename = _decode_header_value(filename)

            is_attachment = ("attachment" in disp) or (filename is not None)
            payload = part.get_payload(decode=True) or b""
            size_bytes = len(payload) if payload else 0

            content_id = part.get("Content-ID")
            if content_id:
                content_id = content_id.strip("<>")

            is_inline = ("inline" in disp) or (content_id is not None and not is_attachment)

            if is_attachment:
                attachments.append({
                    "filename": filename,
                    "content_type": ctype,
                    "size_bytes": size_bytes,
                    "content_id": content_id,
                    "is_inline": 1 if is_inline else 0,
                })
                continue

            # Bodies
            if ctype == "text/plain":
                charset = part.get_content_charset() or "utf-8"
                try:
                    body_text_parts.append(payload.decode(charset, errors="replace"))
                except Exception:
                    body_text_parts.append(payload.decode("utf-8", errors="replace"))
            elif ctype == "text/html":
                charset = part.get_content_charset() or "utf-8"
                try:
                    body_html_parts.append(payload.decode(charset, errors="replace"))
                except Exception:
                    body_html_parts.append(payload.decode("utf-8", errors="replace"))
    else:
        ctype = (msg.get_content_type() or "").lower()
        payload = msg.get_payload(decode=True) or b""
        charset = msg.get_content_charset() or "utf-8"
        text = payload.decode(charset, errors="replace")
        if ctype == "text/html":
            body_html_parts.append(text)
        else:
            body_text_parts.append(text)

    body_text = "\n\n".join([p.strip() for p in body_text_parts if p and p.strip()])
    body_html = "\n\n".join([p.strip() for p in body_html_parts if p and p.strip()])

    # If no text/plain but we do have HTML, create a parsing/search-friendly text
    if not body_text and body_html:
        body_text = _html_to_text_very_basic(body_html)

    has_attachments = 1 if attachments else 0
    return body_text, body_html, attachments, has_attachments


AMAZON_DOMAIN_RE = re.compile(
    r"(?i)\bamazon\.(com|co\.uk|de|fr|es|it|nl|se|pl|be)\b"
)

DOMAIN_TO_MKT = {
    "com": "US",
    "co.uk": "UK",
    "de": "DE",
    "fr": "FR",
    "es": "ES",
    "it": "IT",
    "nl": "NL",
    "se": "SE",
    "pl": "PL",
    "be": "BE",
}

def _guess_marketplace(text: str | None) -> str | None:
    """
    Returns marketplace/country code based on amazon domain mention.
    Examples:
      amazon.de -> DE
      amazon.fr -> FR
      amazon.co.uk -> UK
      amazon.com -> US
    """
    if not text:
        return None

    t = text.lower()
    matches = AMAZON_DOMAIN_RE.findall(t)
    if not matches:
        return None

    # matches is list of strings like ["de", "co.uk", "com", ...]
    # Prefer non-US if present (amazon.com is common in signatures/links)
    unique = []
    for m in matches:
        if m not in unique:
            unique.append(m)

    # Prefer specific EU/UK domains first
    for dom in unique:
        if dom != "com" and dom in DOMAIN_TO_MKT:
            return DOMAIN_TO_MKT[dom]

    # Fall back to US if only amazon.com was found
    return DOMAIN_TO_MKT.get(unique[0], None)


def _extract_case_id(text: str):
    m = CASE_ID_RE.search(text or "")
    if not m:
        return None
    for g in m.groups():
        if g:
            return g
    return None


def _extract_asin(text: str):
    m = ASIN_RE.search(text or "")
    return m.group(0) if m else None


def _extract_fnsku(text: str):
    m = FNSKU_RE.search(text or "")
    return m.group(1) if m else None


def _extract_sku(text: str):
    m = SKU_RE.search(text or "")
    return m.group(1) if m else None


def _connect_imap():
    host = _cfg("IMAP_HOST", "imap.gmail.com")
    port = int(_cfg("IMAP_PORT", 993))
    user = _cfg("EMAIL_USER")
    password = _cfg("APP_PASSWORD")

    ctx = ssl.create_default_context()
    imap = imaplib.IMAP4_SSL(host=host, port=port, ssl_context=ctx)
    imap.login(user, password)
    return imap

def _extract_case_id_prefer_subject(subject: str | None, body_text: str | None) -> str | None:
    """
    Prefer case id in subject. Only fall back to body if subject has none.
    """
    s = subject or ""
    b = body_text or ""

    cid = _extract_case_id(s)
    if cid:
        return cid

    return _extract_case_id(b)

COMPLIANCE_REQUEST_CODE_RE = re.compile(r"\bITC-[0-9]+-[A-F0-9]{6}\b", re.I)


def _get_last_uid(source: str = "amazon") -> int:
    row = fetch_one("SELECT last_uid FROM imap_sync_state WHERE source = %s", (source,))
    if row:
        return int(row["last_uid"] or 0)

    if source != "amazon":
        execute_query("INSERT INTO imap_sync_state (source, last_uid) VALUES (%s, 0)", (source,))
        return 0

    row = fetch_one("SELECT last_uid FROM imap_state WHERE id = 1")
    if not row:
        execute_query("INSERT INTO imap_state (id, last_uid) VALUES (1, 0)")
        last_uid = 0
    else:
        last_uid = int(row["last_uid"] or 0)

    execute_query(
        "INSERT INTO imap_sync_state (source, last_uid) VALUES (%s, %s) ON DUPLICATE KEY UPDATE last_uid = VALUES(last_uid)",
        (source, last_uid),
    )
    return last_uid


def _set_last_uid(uid: int, source: str = "amazon") -> None:
    execute_query(
        "INSERT INTO imap_sync_state (source, last_uid) VALUES (%s, %s) ON DUPLICATE KEY UPDATE last_uid = VALUES(last_uid)",
        (source, uid),
    )
    if source == "amazon":
        execute_query("UPDATE imap_state SET last_uid = %s WHERE id = 1", (uid,))


def _address_set(*headers):
    values = []
    for header in headers:
        values.extend(getaddresses([header or ""]))
    return {addr.lower().strip() for _, addr in values if addr}


def _store_imap_message(uid: int, raw: bytes):
    eml = email.message_from_bytes(raw)

    subject = _decode_header_value(eml.get("Subject"))
    sender = _decode_header_value(eml.get("From"))
    to_raw = _decode_header_value(eml.get("To"))
    cc_raw = _decode_header_value(eml.get("Cc"))
    reply_to_raw = _decode_header_value(eml.get("Reply-To"))
    message_id = _decode_header_value(eml.get("Message-ID"))
    in_reply_to = _decode_header_value(eml.get("In-Reply-To"))
    references_hdr = _decode_header_value(eml.get("References"))

    received_at = None
    dt_raw = eml.get("Date")
    if dt_raw:
        try:
            dt = parsedate_to_datetime(dt_raw)
            received_at = dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
        except Exception:
            received_at = None

    body_text, body_html, attachments, has_attachments = _extract_bodies_and_attachments(eml)
    size_bytes = len(raw) if raw else None
    parse_blob = " ".join([subject, sender, to_raw, cc_raw, body_text])
    gtins = _extract_gtins_from_text(parse_blob)
    case_id = _extract_case_id_prefer_subject(subject, body_text)
    asin = _extract_asin(parse_blob)
    fnsku = _extract_fnsku(parse_blob)
    sku = _extract_sku(parse_blob)
    marketplace = _guess_marketplace(parse_blob)
    snippet_text = _normalize_ws(body_text)
    snippet = snippet_text[:279] + ("..." if snippet_text and len(snippet_text) > 279 else "")

    if not fetch_one("SELECT id FROM imap_messages WHERE uid = %s", (uid,)):
        execute_insert(
            """
            INSERT INTO imap_messages
            (uid, subject, sender, received_at, snippet,
             case_id, asin, marketplace,
             message_id, in_reply_to, references_hdr,
             to_raw, cc_raw, reply_to_raw,
             body_text, body_html, raw_rfc822,
             has_attachments, size_bytes)
            VALUES
            (%s,%s,%s,%s,%s,
             %s,%s,%s,
             %s,%s,%s,
             %s,%s,%s,
             %s,%s,%s,
             %s,%s)
            """,
            (
                uid, subject, sender, received_at, snippet,
                case_id, asin, marketplace,
                message_id, in_reply_to, references_hdr,
                to_raw, cc_raw, reply_to_raw,
                body_text, body_html, raw,
                has_attachments, size_bytes
            ),
        )

        if attachments:
            for a in attachments:
                execute_insert(
                    """
                    INSERT INTO imap_attachments
                    (message_uid, filename, content_type, size_bytes, content_id, is_inline)
                    VALUES (%s,%s,%s,%s,%s,%s)
                    """,
                    (
                        uid,
                        a.get("filename"),
                        a.get("content_type"),
                        a.get("size_bytes"),
                        a.get("content_id"),
                        a.get("is_inline", 0),
                    ),
                )

    return {
        "uid": uid,
        "subject": subject,
        "sender": sender,
        "to_raw": to_raw,
        "cc_raw": cc_raw,
        "reply_to_raw": reply_to_raw,
        "message_id": message_id,
        "in_reply_to": in_reply_to,
        "references_hdr": references_hdr,
        "body_text": body_text,
        "body_html": body_html,
        "case_id": case_id,
        "asin": asin,
        "fnsku": fnsku,
        "sku": sku,
        "marketplace": marketplace,
        "gtins": gtins,
    }


def sync_gmail_imap(folder: str = "INBOX", gmail_label: str | None = "Amazon", limit: int = 500) -> int:
    """
    Incremental sync using IMAP UID.
    Stores full bodies + key headers + raw RFC822.
    Stores attachment metadata in imap_attachments.
    """
    last_uid = _get_last_uid("amazon")

    imap = _connect_imap()
    try:
        typ, _ = imap.select(folder, readonly=True)
        if typ != "OK":
            raise RuntimeError(f"IMAP select failed for {folder}")

        if gmail_label:
            criteria = f'(UID {last_uid + 1}:* X-GM-RAW "label:{gmail_label}")'
        else:
            criteria = f"(UID {last_uid + 1}:*)"

        typ, data = imap.uid("SEARCH", None, criteria)
        if typ != "OK":
            raise RuntimeError(f"IMAP SEARCH failed: {typ} {data}")

        uid_bytes = data[0].split() if data and data[0] else []
        if not uid_bytes:
            return 0

        uids = [int(x) for x in uid_bytes][-limit:]
        max_uid_seen = last_uid
        inserted = 0

        for uid in uids:
            max_uid_seen = max(max_uid_seen, uid)

            # Dedupe
            if fetch_one("SELECT id FROM imap_messages WHERE uid = %s", (uid,)):
                continue

            typ, msg_data = imap.uid("FETCH", str(uid), "(RFC822)")
            if typ != "OK" or not msg_data or not msg_data[0]:
                continue

            raw = msg_data[0][1]  # bytes
            eml = email.message_from_bytes(raw)

            # Headers
            subject = _decode_header_value(eml.get("Subject"))
            sender = _decode_header_value(eml.get("From"))
            to_raw = _decode_header_value(eml.get("To"))
            cc_raw = _decode_header_value(eml.get("Cc"))
            reply_to_raw = _decode_header_value(eml.get("Reply-To"))

            message_id = _decode_header_value(eml.get("Message-ID"))
            in_reply_to = _decode_header_value(eml.get("In-Reply-To"))
            references_hdr = _decode_header_value(eml.get("References"))

            # Date
            received_at = None
            dt_raw = eml.get("Date")
            if dt_raw:
                try:
                    dt = parsedate_to_datetime(dt_raw)
                    if dt.tzinfo:
                        received_at = dt.astimezone(timezone.utc).replace(tzinfo=None)
                    else:
                        received_at = dt
                except Exception:
                    received_at = None

            # Body + attachments
            body_text, body_html, attachments, has_attachments = _extract_bodies_and_attachments(eml)
            size_bytes = len(raw) if raw else None

            # Parsing identifiers from full content
            parse_blob = " ".join([subject, sender, to_raw, cc_raw, body_text])
            gtins = _extract_gtins_from_text(parse_blob)
            case_id = _extract_case_id_prefer_subject(subject, body_text)
            asin = _extract_asin(parse_blob)
            fnsku = _extract_fnsku(parse_blob)
            sku = _extract_sku(parse_blob)
            marketplace = _guess_marketplace(parse_blob)

            # Keep snippet column populated for list preview (derived from body_text)
            snippet = _normalize_ws(body_text)[:279] + ("…" if body_text and len(_normalize_ws(body_text)) > 279 else "")

            execute_insert(
                """
                INSERT INTO imap_messages
                (uid, subject, sender, received_at, snippet,
                 case_id, asin, marketplace,
                 message_id, in_reply_to, references_hdr,
                 to_raw, cc_raw, reply_to_raw,
                 body_text, body_html, raw_rfc822,
                 has_attachments, size_bytes)
                VALUES
                (%s,%s,%s,%s,%s,
                 %s,%s,%s,
                 %s,%s,%s,
                 %s,%s,%s,
                 %s,%s,%s,
                 %s,%s)
                """,
                (
                    uid, subject, sender, received_at, snippet,
                    case_id, asin, marketplace,
                    message_id, in_reply_to, references_hdr,
                    to_raw, cc_raw, reply_to_raw,
                    body_text, body_html, raw,
                    has_attachments, size_bytes
                ),
            )

            if case_id:
                case_pk = get_or_create_case(
                    amazon_case_id=case_id,
                    title=subject,
                    marketplace=marketplace
                )
                link_email_to_case(case_pk, uid, linked_by="auto")
                maybe_reopen_case(case_pk, sender, body_text)

                # If we parsed identities, attach them too (optional but useful)
                if asin:
                    add_identity(case_pk, "ASIN", asin, source="parsed")
                if fnsku:
                    add_identity(case_pk, "FNSKU", fnsku, source="parsed")
                if sku:
                    add_identity(case_pk, "SKU", sku, source="parsed")

                for g in gtins:
                    add_identity(case_pk, "GTIN", g, source="parsed")

            # Insert attachment metadata
            if attachments:
                for a in attachments:
                    execute_insert(
                        """
                        INSERT INTO imap_attachments
                        (message_uid, filename, content_type, size_bytes, content_id, is_inline)
                        VALUES (%s,%s,%s,%s,%s,%s)
                        """,
                        (
                            uid,
                            a.get("filename"),
                            a.get("content_type"),
                            a.get("size_bytes"),
                            a.get("content_id"),
                            a.get("is_inline", 0),
                        ),
                    )

            inserted += 1

        if max_uid_seen > last_uid:
            _set_last_uid(max_uid_seen, "amazon")

        return inserted

    finally:
        try:
            imap.logout()
        except Exception:
            pass


def _request_code_from_text(*values):
    text = " ".join(v or "" for v in values)
    match = COMPLIANCE_REQUEST_CODE_RE.search(text)
    return match.group(0).upper() if match else None


def _message_id_header_match(in_reply_to=None, references_hdr=None):
    headers_blob = " ".join([in_reply_to or "", references_hdr or ""])
    if not headers_blob.strip():
        return None

    return fetch_one("""
        SELECT request_id
        FROM compliance_request_sends
        WHERE message_id IS NOT NULL
          AND message_id <> ''
          AND %s LIKE CONCAT('%%', message_id, '%%')
        ORDER BY id DESC
        LIMIT 1
    """, (headers_blob,))


def _compliance_request_from_code(code):
    if not code:
        return None
    return fetch_one("SELECT id FROM compliance_document_requests WHERE request_code = %s", (code,))


def _parse_header_fetch(msg_data):
    header_bytes = b""
    if msg_data and msg_data[0]:
        header_bytes = msg_data[0][1] or b""
    eml = email.message_from_bytes(header_bytes)
    return {
        "subject": _decode_header_value(eml.get("Subject")),
        "sender": _decode_header_value(eml.get("From")),
        "reply_to_raw": _decode_header_value(eml.get("Reply-To")),
        "message_id": _decode_header_value(eml.get("Message-ID")),
        "in_reply_to": _decode_header_value(eml.get("In-Reply-To")),
        "references_hdr": _decode_header_value(eml.get("References")),
    }


def _bodystructure_bytes(bodystructure_data):
    chunks = []
    for item in bodystructure_data or []:
        if isinstance(item, tuple):
            chunks.extend(part for part in item if isinstance(part, (bytes, bytearray)))
        elif isinstance(item, (bytes, bytearray)):
            chunks.append(item)
    return b" ".join(chunks)


def _zip_filename_from_bodystructure(bodystructure_text):
    for value in re.findall(r'"([^"]+)"', bodystructure_text or ""):
        if value.lower().endswith(".zip"):
            return value
    return None


def _bodystructure_has_zip_attachment(bodystructure_data):
    raw = _bodystructure_bytes(bodystructure_data)
    text = raw.decode("utf-8", errors="ignore")
    lowered = text.lower()
    has_zip = (
        '"application" "zip"' in lowered
        or '"application" "x-zip-compressed"' in lowered
        or ".zip" in lowered
    )
    if not has_zip:
        return False, None
    return True, _zip_filename_from_bodystructure(text)


def _store_skipped_compliance_zip_email(uid, headers, zip_filename):
    subject = headers.get("subject")
    sender = headers.get("sender")
    message_id = headers.get("message_id")
    in_reply_to = headers.get("in_reply_to")
    references_hdr = headers.get("references_hdr")
    reply_to_raw = headers.get("reply_to_raw")
    filename = zip_filename or "ZIP attachment"
    body_text = (
        "Full compliance reply download was skipped because the email contains a ZIP attachment. "
        f"Skipped attachment: {filename}. Ask the supplier to resend the documents as individual PDF files."
    )

    if not fetch_one("SELECT id FROM imap_messages WHERE uid = %s", (uid,)):
        execute_insert(
            """
            INSERT INTO imap_messages
            (uid, subject, sender, received_at, snippet,
             case_id, asin, marketplace,
             message_id, in_reply_to, references_hdr,
             to_raw, cc_raw, reply_to_raw,
             body_text, body_html, raw_rfc822,
             has_attachments, size_bytes)
            VALUES
            (%s,%s,%s,NOW(),%s,
             NULL,NULL,NULL,
             %s,%s,%s,
             NULL,NULL,%s,
             %s,NULL,NULL,
             1,NULL)
            """,
            (
                uid,
                subject,
                sender,
                body_text[:279],
                message_id,
                in_reply_to,
                references_hdr,
                reply_to_raw,
                body_text,
            ),
        )


def _compliance_header_match(headers):
    code = _request_code_from_text(headers.get("subject"))
    row = _compliance_request_from_code(code)
    if row:
        return row["id"], "request_code"

    row = _message_id_header_match(headers.get("in_reply_to"), headers.get("references_hdr"))
    if row:
        return row["request_id"], "thread"

    return None, None


def _supplier_contact_emails():
    rows = fetch_all("""
        SELECT recipient_email
        FROM compliance_supplier_contacts
        WHERE enabled = 1
          AND recipient_email IS NOT NULL
          AND recipient_email <> ''
    """)
    return {row["recipient_email"].strip().lower() for row in rows if row.get("recipient_email")}


def _match_compliance_request(parsed):
    code = _request_code_from_text(parsed.get("subject"), parsed.get("body_text"))
    row = _compliance_request_from_code(code)
    if row:
        return row["id"], "request_code"

    row = _message_id_header_match(parsed.get("in_reply_to"), parsed.get("references_hdr"))
    if row:
        return row["request_id"], "thread"

    text = " ".join([
        parsed.get("subject") or "",
        parsed.get("body_text") or "",
        parsed.get("asin") or "",
    ]).lower()
    candidates = fetch_all("""
        SELECT r.id, p.ASIN, p.ProductTitle, p.Modelnumber
        FROM compliance_document_requests r
        JOIN ProductInfo p ON p.idProductInfo = r.idProductInfo
        WHERE r.status IN ('sent', 'failed', 'reply_received')
        ORDER BY r.sent_at DESC, r.created_at DESC
        LIMIT 500
    """)
    for row in candidates:
        modelnumber = (row.get("Modelnumber") or "").strip().lower()
        asin = (row.get("ASIN") or "").strip().lower()
        title = (row.get("ProductTitle") or "").strip().lower()
        if modelnumber and modelnumber in text:
            return row["id"], "modelnumber"
        if asin and asin in text:
            return row["id"], "asin"
        if title and len(title) >= 12 and title in text:
            return row["id"], "title"

    return None, None


def _link_compliance_email(request_id, uid, match_type):
    execute_query("""
        INSERT IGNORE INTO compliance_request_emails (request_id, message_uid, match_type, matched_at)
        VALUES (%s, %s, %s, NOW())
    """, (request_id, uid, match_type))
    execute_query("""
        UPDATE compliance_document_requests
        SET status = 'reply_received', last_reply_at = NOW(), updated_at = NOW()
        WHERE id = %s
    """, (request_id,))

    attachments = fetch_all("""
        SELECT id, filename, content_type, size_bytes
        FROM imap_attachments
        WHERE message_uid = %s
          AND COALESCE(is_inline, 0) = 0
    """, (uid,))
    for attachment in attachments:
        execute_query("""
            INSERT IGNORE INTO compliance_request_attachments (
                request_id, message_uid, imap_attachment_id, filename,
                content_type, size_bytes, status, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, 'received', NOW())
        """, (
            request_id,
            uid,
            attachment.get("id"),
            attachment.get("filename"),
            attachment.get("content_type"),
            attachment.get("size_bytes"),
        ))


def _link_skipped_zip_compliance_email(request_id, uid, match_type, headers, zip_filename):
    filename = zip_filename or "ZIP attachment"
    _store_skipped_compliance_zip_email(uid, headers, filename)
    _link_compliance_email(request_id, uid, match_type)
    if not fetch_one("""
        SELECT id
        FROM compliance_request_attachments
        WHERE request_id = %s
          AND message_uid = %s
          AND content_type = 'application/zip'
          AND status = 'dismissed'
        LIMIT 1
    """, (request_id, uid)):
        execute_query("""
            INSERT INTO compliance_request_attachments (
                request_id, message_uid, imap_attachment_id, filename,
                content_type, size_bytes, status, created_at
            )
            VALUES (%s, %s, NULL, %s, %s, NULL, 'dismissed', NOW())
        """, (
            request_id,
            uid,
            filename,
            "application/zip",
        ))
    logging.warning(
        "Skipped full compliance email download for UID %s because it contains a ZIP attachment: %s",
        uid,
        filename,
    )


def _compliance_uid_already_handled(uid):
    return bool(fetch_one("""
        SELECT 1
        FROM compliance_request_emails
        WHERE message_uid = %s
        LIMIT 1
    """, (uid,)) or fetch_one("""
        SELECT 1
        FROM compliance_request_attachments
        WHERE message_uid = %s
        LIMIT 1
    """, (uid,)))


def sync_compliance_imap(folder: str = "INBOX", limit: int = 500) -> int:
    """
    Sync supplier compliance replies into imap_messages and link them to compliance requests.
    """
    last_uid = _get_last_uid("compliance")

    imap = _connect_imap()
    try:
        typ, _ = imap.select(folder, readonly=True)
        if typ != "OK":
            raise RuntimeError(f"IMAP select failed for {folder}")

        criteria = f"(UID {last_uid + 1}:*)"
        typ, data = imap.uid("SEARCH", None, criteria)
        if typ != "OK":
            raise RuntimeError(f"IMAP SEARCH failed: {typ} {data}")

        uid_bytes = data[0].split() if data and data[0] else []
        if not uid_bytes:
            return 0

        uids = [int(x) for x in uid_bytes][-limit:]
        max_uid_seen = last_uid
        linked = 0

        for uid in uids:
            max_uid_seen = max(max_uid_seen, uid)
            if _compliance_uid_already_handled(uid):
                logging.info("Compliance sync skipping already handled email uid=%s", uid)
                continue

            typ, header_data = imap.uid(
                "FETCH",
                str(uid),
                "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM REPLY-TO MESSAGE-ID IN-REPLY-TO REFERENCES)])"
            )
            if typ != "OK" or not header_data or not header_data[0]:
                continue

            headers = _parse_header_fetch(header_data)
            request_id, match_type = _compliance_header_match(headers)
            if not request_id:
                continue

            if fetch_one("SELECT id FROM imap_messages WHERE uid = %s", (uid,)):
                logging.info(
                    "Compliance sync matched already archived email uid=%s request_id=%s match_type=%s subject=%r from=%r; linking without full IMAP download",
                    uid,
                    request_id,
                    match_type,
                    headers.get("subject"),
                    headers.get("from"),
                )
                _link_compliance_email(request_id, uid, match_type)
                linked += 1
                continue

            typ, bodystructure_data = imap.uid("FETCH", str(uid), "(BODYSTRUCTURE)")
            if typ == "OK":
                has_zip, zip_filename = _bodystructure_has_zip_attachment(bodystructure_data)
                if has_zip:
                    logging.info(
                        "Compliance sync matched email uid=%s request_id=%s match_type=%s subject=%r from=%r; skipping full download because ZIP attachment was detected",
                        uid,
                        request_id,
                        match_type,
                        headers.get("subject"),
                        headers.get("from"),
                    )
                    _link_skipped_zip_compliance_email(request_id, uid, match_type, headers, zip_filename)
                    linked += 1
                    continue

            logging.info(
                "Compliance sync matched email uid=%s request_id=%s match_type=%s subject=%r from=%r; downloading full RFC822 message",
                uid,
                request_id,
                match_type,
                headers.get("subject"),
                headers.get("from"),
            )
            typ, msg_data = imap.uid("FETCH", str(uid), "(RFC822)")
            if typ != "OK" or not msg_data or not msg_data[0]:
                logging.warning(
                    "Compliance sync failed to download matched email uid=%s request_id=%s match_type=%s subject=%r from=%r; response=%s",
                    uid,
                    request_id,
                    match_type,
                    headers.get("subject"),
                    headers.get("from"),
                    typ,
                )
                continue

            parsed = _store_imap_message(uid, msg_data[0][1])
            full_request_id, full_match_type = _match_compliance_request(parsed)
            request_id = full_request_id or request_id
            match_type = full_match_type or match_type

            _link_compliance_email(request_id, uid, match_type)
            linked += 1

        if max_uid_seen > last_uid:
            _set_last_uid(max_uid_seen, "compliance")

        return linked

    finally:
        try:
            imap.logout()
        except Exception:
            pass
