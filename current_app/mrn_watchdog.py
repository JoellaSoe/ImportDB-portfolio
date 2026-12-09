#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, sys, csv, io, smtplib, mysql.connector, psutil
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime
from dotenv import load_dotenv, find_dotenv

# ── Config ────────────────────────────────────────────────────────────────────
dotenv_path = find_dotenv()
if dotenv_path:
    load_dotenv(dotenv_path)

DB_CFG = {
    'host': os.getenv('DB_HOST'),
    'user': os.getenv('DB_USER'),
    'password': os.getenv('DB_PASSWORD'),
    'database': os.getenv('DB_NAME'),
    'port': int(os.getenv('DB_PORT', '3306')),
}

SMTP_HOST     = os.getenv('SMTP_HOST', 'smtp.gmail.com')
SMTP_PORT     = int(os.getenv('SMTP_PORT', '465'))
EMAIL_USER    = os.getenv('EMAIL_USER')
APP_PASSWORD  = os.getenv('APP_PASSWORD')
TO_EMAIL      = os.getenv('MRN_ALERT_TO', os.getenv('DPD_CC_EMAIL', 'contact-1@example.test'))
CC_EMAIL      = os.getenv('MRN_ALERT_CC', 'contact-2@example.test')

# Alert threshold based on SHIPMENT AGE (days since amazon_shipments.created_at)
SHIPMENT_AGE_DAYS = int(os.getenv('MRN_ALERT_SHIPMENT_AGE_DAYS', '20'))

# If your creation column has a different name, set this env:
# export MRN_CREATED_COL=created_at
CREATED_COL   = os.getenv('MRN_CREATED_COL', 'created_at')

# ── Single-instance guard: kill older instances of this script ────────────────
def kill_other_instances():
    me = os.getpid()
    this_basename = os.path.basename(__file__)
    for p in psutil.process_iter(['pid','cmdline']):
        pid = p.info.get('pid')
        if not pid or pid == me:
            continue
        cmd = p.info.get('cmdline') or []
        # Match either direct script call or python .../mrn_watchdog.py
        if any(this_basename in part for part in cmd):
            try:
                p.kill()
            except Exception:
                pass

# ── Email ─────────────────────────────────────────────────────────────────────
def send_email(subject: str, body_text: str, csv_bytes: bytes | None, filename: str = 'missing_mrn.csv'):
    if not EMAIL_USER or not APP_PASSWORD:
        raise RuntimeError('SMTP credentials not configured (EMAIL_USER/APP_PASSWORD)')
    msg = MIMEMultipart()
    msg['From'] = EMAIL_USER
    msg['To'] = TO_EMAIL
    if CC_EMAIL:
        msg['Cc'] = CC_EMAIL
    msg['Subject'] = subject
    msg.attach(MIMEText(body_text, 'plain'))
    if csv_bytes:
        from email.mime.base import MIMEBase
        from email import encoders
        part = MIMEBase('application', 'octet-stream')
        part.set_payload(csv_bytes)
        encoders.encode_base64(part)
        part.add_header('Content-Disposition', f'attachment; filename="{filename}"')
        msg.attach(part)
    rcpts = [TO_EMAIL] + ([CC_EMAIL] if CC_EMAIL else [])
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as s:
        s.login(EMAIL_USER, APP_PASSWORD)
        s.sendmail(EMAIL_USER, rcpts, msg.as_string())

# ── DB logic ──────────────────────────────────────────────────────────────────
def fetch_rows(conn):
    cur = conn.cursor()
    # Ensure creation column exists; if not, fallback to boxes.requested_at
    cur.execute("""
        SELECT COUNT(*) FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'amazon_shipments'
          AND COLUMN_NAME = %s
    """, (CREATED_COL,))
    has_created = cur.fetchone()[0] == 1

    if has_created:
        age_expr = f"TIMESTAMPDIFF(DAY, a.{CREATED_COL}, NOW())"
        created_ref = f"a.{CREATED_COL}"
    else:
        age_expr = "TIMESTAMPDIFF(DAY, b.requested_at, NOW())"
        created_ref = "b.requested_at"

    query = f"""
        SELECT
            b.trackingId,
            b.shipment_confirmation_id,
            a.shipment_name,
            a.shipment_status,
            COALESCE({created_ref}, b.requested_at) AS created_reference,
            {age_expr} AS shipment_age_days,
            b.mrn_status,
            b.requested,
            b.dpd_seen_in_gb
        FROM shipment_boxes b
        JOIN amazon_shipments a ON a.shipment_confirmation_id = b.shipment_confirmation_id
        WHERE
            b.requested = 1
            AND b.mrn_status = 'REQUESTED'
            AND b.dpd_seen_in_gb = 1
            AND (b.mrn IS NULL OR b.mrn = '')
            AND (a.shipment_status IS NULL OR a.shipment_status <> 'CANCELLED')
            AND {age_expr} >= %s
        ORDER BY {created_ref} ASC
    """
    cur.execute(query, (SHIPMENT_AGE_DAYS,))
    rows = cur.fetchall()
    cur.close()
    return rows, has_created

def build_csv(rows):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(['trackingId','shipment_confirmation_id','shipment_name','shipment_status','created_or_requested_at','shipment_age_days'])
    for r in rows:
        trackingId, conf_id, ship_name, ship_status, created_ref, age_days, mrn_status, requested, seen_gb = r
        w.writerow([trackingId, conf_id, ship_name or '', ship_status or '', created_ref or '', age_days or ''])
    return out.getvalue().encode('utf-8')

# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    kill_other_instances()  # ensure single run

    conn = mysql.connector.connect(**DB_CFG)
    try:
        rows, has_created = fetch_rows(conn)
        if not rows:
            # Nothing to report; exit cleanly
            return 0

        csv_bytes = build_csv(rows)
        basis = f"shipment age ≥ {SHIPMENT_AGE_DAYS} days"
        if not has_created:
            basis += " (fallback to requested_at; creation column not found)"
        body = (
            f"{len(rows)} shipments are missing MRNs based on {basis}.\n\n"
            f"Included only if: requested=1, status=REQUESTED, seen in GB, not cancelled, MRN empty.\n"
        )
        subject = f"[MRN Watchdog] Missing MRNs ({basis})"
        send_email(subject, body, csv_bytes)
        return 0
    finally:
        conn.close()

if __name__ == '__main__':
    sys.exit(main())
