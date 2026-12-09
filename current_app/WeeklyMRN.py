#!/usr/bin/env python3
import os
import sys
import json
import logging
from datetime import datetime
import smtplib
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from dotenv import load_dotenv, find_dotenv
import pandas as pd
import mysql.connector
from mrn_listener import get_amazon_shipment_status
import dpd

# Load environment variables
dotenv_path = find_dotenv()
if dotenv_path:
    load_dotenv(dotenv_path)
else:
    logging.warning('No .env file found; using system environment variables')

# SMTP / Email configuration
SMTP_HOST     = os.getenv('SMTP_HOST', 'smtp.gmail.com')
SMTP_PORT     = int(os.getenv('SMTP_PORT', '465'))
USERNAME      = os.getenv('EMAIL_USER')
APP_PASSWORD  = os.getenv('APP_PASSWORD')
TO_EMAIL      = os.getenv('DPD_TO_EMAIL', 'contact-1@example.test')
CC_EMAIL      = os.getenv('DPD_CC_EMAIL', 'contact-2@example.test')

# Test email for dry-run
TEST_TO_EMAIL = 'contact-3@example.test'
TEST_CC_EMAIL = ''

# Database configuration
db_config = {
    'host':     os.getenv('DB_HOST'),
    'user':     os.getenv('DB_USER'),
    'password': os.getenv('DB_PASSWORD'),
    'database': os.getenv('DB_NAME'),
    'port':     int(os.getenv('DB_PORT', '3306'))
}

# Logging setup
def setup_logging(log_file='weekly_request.log'):
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    fh = logging.FileHandler(log_file)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

# Function to send email with attachment
def send_email(subject: str, body: str, attachment_path: str, to_email: str = None, cc_email: str = None):
    recipient = to_email or TO_EMAIL
    cc = cc_email if cc_email is not None else CC_EMAIL
    if not USERNAME or not APP_PASSWORD:
        raise RuntimeError('SMTP credentials not set in environment')

    msg = MIMEMultipart()
    msg['From'] = USERNAME
    msg['To'] = recipient
    if cc:
        msg['Cc'] = cc
    msg['Subject'] = subject

    msg.attach(MIMEText(body, 'plain'))

    # Attach the Excel file
    part = MIMEBase('application', 'octet-stream')
    with open(attachment_path, 'rb') as f:
        part.set_payload(f.read())
    encoders.encode_base64(part)
    part.add_header(
        'Content-Disposition',
        f'attachment; filename="{os.path.basename(attachment_path)}"'
    )
    msg.attach(part)

    recipients = [recipient] + ([cc] if cc else [])
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as server:
        server.login(USERNAME, APP_PASSWORD)
        server.sendmail(USERNAME, recipients, msg.as_string())
    logging.info(f"Email sent to {recipient}" + (f" and {cc}" if cc else ""))

# Main job: extract dates, build Excel, email, and mark requested
def weekly_request_job():
    logging.info('Starting weekly DPD request export (new + overdue)')

    conn = mysql.connector.connect(**db_config)
    cursor = conn.cursor(dictionary=True)

    # New OR overdue(>30d, not received)
    cursor.execute('''
        SELECT
            a.shipment_confirmation_id,
            a.shipment_name,
            a.dpd_request,
            b.trackingId,
            b.requested,
            b.requested_at
        FROM amazon_shipments a
        JOIN shipment_boxes b ON a.shipment_confirmation_id = b.shipment_confirmation_id
        WHERE
        (
            b.requested = 0
            OR
            (
                b.requested = 1
                AND STR_TO_DATE(
                    SUBSTRING_INDEX(
                        SUBSTRING_INDEX(a.shipment_name, '(', -1),
                        ')',
                        1
                    ),
                    '%d/%m/%Y %H:%i'
                ) < NOW() - INTERVAL 30 DAY
                AND b.mrn_received_at IS NULL
                AND (b.mrn_status IS NULL OR b.mrn_status IN ('PENDING','REQUESTED'))
            )
        )
        AND COALESCE(b.replaced, 0) = 0
        AND COALESCE(b.done, 0) = 0
        AND a.dpd_request IS NOT NULL
        AND b.trackingId IS NOT NULL
        AND b.trackingId <> ''
    ''')
    rows = cursor.fetchall()
    logging.info(f'Found {len(rows)} shipments to include (new + overdue)')

    data = []
    ids_to_mark = []

    # --- DPD auth (credentials + token) ---
    try:
        dpd_credentials = dpd.load_credentials("dpd_credentials.json")
    except FileNotFoundError as e:
        logging.error(str(e))
        cursor.close()
        conn.close()
        return

    token = None
    try:
        token = dpd.load_auth_token("dpd_auth.json")
    except Exception:
        token = None

    if not token or not dpd.is_token_valid(token):
        auth_resp = dpd.get_dpd_auth_token(dpd_credentials)
        if not auth_resp:
            logging.error("Could not obtain DPD auth token")
            cursor.close()
            conn.close()
            return
        token = dpd.save_auth_token(auth_resp, "dpd_auth.json")

    def _seen_in_uk(tracking_id: str) -> bool:
        pln = dpd.resolve_parcel_label_number(dpd_credentials, token, tracking_id) or (str(tracking_id).strip() if str(tracking_id).strip().isdigit() else None)
        if not pln:
            logging.warning(f"{tracking_id}: could not resolve to parcelLabelNumber – treating as not in GB")
            return False
        tr = dpd.get_parcel_tracking_data(dpd_credentials, token, pln)
        if not tr:
            logging.warning(f"{tracking_id}: no tracking data returned – treating as not in GB")
            return False
        seen = dpd.tracking_seen_in_country(tr, country_markers=("(GB)", "(UK)"))
        if not seen:
            try:
                td = tr.get("getTrackingDataResponse", tr).get("trackingresult", {})
                statuses = td.get("statusInfo", []) or []
                last = statuses[-1] if statuses else {}
                loc = last.get("location", {})
                loc_text = loc.get("content") if isinstance(loc, dict) else str(loc)
                logging.info(f"{tracking_id}: last known location '{loc_text}' – not GB/UK")
            except Exception:
                pass
        return seen

    for r in rows:
        tc_id = r['trackingId']
        conf_id = r['shipment_confirmation_id']
        ship_name = r['shipment_name']
        is_overdue = bool(r['requested'])  # requested==1 in the query only when overdue

        logging.info(f"{tc_id}: {'OVERDUE' if is_overdue else 'NEW'} candidate")

        # Zapfilment skip
        if ship_name and 'zapfilment' in ship_name.lower():
            logging.info(f"{tc_id} shipment_name contains 'zapfilment': setting MRN to Zappies and skipping")
            cursor.execute(
                "UPDATE shipment_boxes SET mrn=%s, requested=1, mrn_status='ZAPPIES', "
                "requested_at=COALESCE(requested_at, NOW()), mrn_received_at=NOW(), last_checked_at=NOW() "
                "WHERE trackingId=%s",
                ('Zappies', tc_id)
            )
            conn.commit()
            continue

        # Load DPD request payload
        try:
            payload = json.loads(r['dpd_request']) if isinstance(r['dpd_request'], str) else r['dpd_request']
        except Exception as e:
            logging.error(f"Invalid JSON for {tc_id}: {e}")
            continue

        # AMAZON CANCELLED
        status = get_amazon_shipment_status(tc_id)
        if status and status.upper() == 'CANCELLED':
            logging.info(f"{tc_id} is CANCELLED: marking and skipping")
            cursor.execute(
                "UPDATE shipment_boxes SET mrn=%s, requested=1, mrn_status='CANCELLED', "
                "requested_at=COALESCE(requested_at, NOW()), mrn_received_at=NOW(), last_checked_at=NOW() "
                "WHERE trackingId=%s",
                ('CANCELLED', tc_id)
            )
            cursor.execute(
                "UPDATE amazon_shipments SET shipment_status='CANCELLED' WHERE shipment_confirmation_id=%s",
                (conf_id,)
            )
            conn.commit()
            continue

        # Only request MRN if seen in GB
        if not _seen_in_uk(tc_id):
            logging.info(f"{tc_id} never scanned in GB – skipping MRN request for this parcel")
            cursor.execute(
                "UPDATE shipment_boxes SET mrn_status='SKIPPED_NOT_GB', dpd_seen_in_gb=0, last_checked_at=NOW() WHERE trackingId=%s",
                (tc_id,)
            )
            conn.commit()
            continue

        # Parse customsInvoiceDate
        try:
            date_str = payload[0]['order']['parcels'][0]['international']['customsInvoiceDate']
            invoice_dt = datetime.strptime(date_str, '%Y%m%d').date()
        except Exception as e:
            logging.error(f"Error parsing JSON for {conf_id}: {e}")
            continue

        data.append({
            'shipment_confirmation_id': conf_id,
            'shipment_name': ship_name,
            'trackingId': tc_id,
            'customsInvoiceDate': invoice_dt
        })
        ids_to_mark.append(tc_id)

    if not data:
        logging.info('No valid (non-cancelled) records to export. Exiting job.')
        cursor.close()
        conn.close()
        return

    # Build and write Excel
    df = pd.DataFrame(data)
    output_file = os.path.join(os.getcwd(), 'dpd_tracking_dates.xlsx')
    with pd.ExcelWriter(output_file, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='DPD Requests')
    logging.info(f'Exported {len(df)} rows to {output_file}')

    # Send it off – subject/body unchanged
    subject = 'DPD MRN Request with Customs Invoice Dates'
    body    = 'Please find attached the tracking IDs with their customs invoice dates.'
    send_email(subject, body, output_file)

    # Mark exported as requested (preserve requested_at for overdue)
    placeholders = ','.join(['%s'] * len(ids_to_mark))
    cursor.execute(
        f"UPDATE shipment_boxes "
        f"SET requested = 1, mrn_status='REQUESTED', requested_at=COALESCE(requested_at, NOW()), "
        f"dpd_seen_in_gb=1, last_checked_at=NOW() "
        f"WHERE trackingId IN ({placeholders})",
        tuple(ids_to_mark)
    )
    conn.commit()
    logging.info(f'Marked {len(ids_to_mark)} tracking IDs as requested')

    cursor.close()
    conn.close()


def weekly_request_job_test():
    logging.info('Starting TEST weekly DPD request export (new + overdue)')

    conn = mysql.connector.connect(**db_config)
    cursor = conn.cursor(dictionary=True)

    # New OR overdue(>30d, not received)
    cursor.execute('''
        SELECT
            a.shipment_confirmation_id,
            a.shipment_name,
            a.dpd_request,
            b.trackingId,
            b.requested,
            b.requested_at
        FROM amazon_shipments a
        JOIN shipment_boxes b ON a.shipment_confirmation_id = b.shipment_confirmation_id
        WHERE
            (
                b.requested = 1
                AND STR_TO_DATE(
                    SUBSTRING_INDEX(
                        SUBSTRING_INDEX(a.shipment_name, '(', -1),
                        ')',
                        1
                    ),
                    '%d/%m/%Y %H:%i'
                    ) < NOW() - INTERVAL 30 DAY
                AND b.mrn_received_at IS NULL
                AND (b.mrn_status IS NULL OR b.mrn_status IN ('PENDING','REQUESTED'))
            )
          AND COALESCE(b.replaced, 0) = 0
          AND COALESCE(b.done, 0) = 0
          AND a.dpd_request IS NOT NULL
          AND b.trackingId IS NOT NULL
          AND b.trackingId <> ''
    ''')
    rows = cursor.fetchall()
    logging.info(f'[TEST] Found {len(rows)} shipments to include (new + overdue)')

    data = []

    # --- DPD auth for test run (needed for GB check) ---
    try:
        dpd_credentials = dpd.load_credentials("dpd_credentials.json")
    except FileNotFoundError as e:
        logging.error(str(e))
        cursor.close()
        conn.close()
        return

    try:
        token = dpd.load_auth_token("dpd_auth.json")
    except Exception:
        token = None
    if not token or not dpd.is_token_valid(token):
        auth_resp = dpd.get_dpd_auth_token(dpd_credentials)
        if not auth_resp:
            logging.error("[TEST] Could not obtain DPD auth token")
            cursor.close()
            conn.close()
            return
        token = dpd.save_auth_token(auth_resp, "dpd_auth.json")

    def _seen_in_uk(tracking_id: str) -> bool:
        # Match main job: resolve to parcelLabelNumber and allow GB/UK markers
        pln = dpd.resolve_parcel_label_number(dpd_credentials, token, tracking_id) or (str(tracking_id).strip() if str(tracking_id).strip().isdigit() else None)
        if not pln:
            logging.warning(f"[TEST] {tracking_id}: could not resolve to parcelLabelNumber – treating as not in GB")
            return False
        tr = dpd.get_parcel_tracking_data(dpd_credentials, token, pln)
        if not tr:
            logging.warning(f"[TEST] {tracking_id}: no tracking data returned – treating as not in GB")
            return False
        return dpd.tracking_seen_in_country(tr, country_markers=("(GB)", "(UK)"))

    for r in rows:
        tc_id = r['trackingId']
        conf_id = r['shipment_confirmation_id']
        ship_name = r['shipment_name']
        is_overdue = bool(r['requested'])  # requested==1 in the query only when overdue

        logging.info(f"[TEST] {tc_id}: {'OVERDUE' if is_overdue else 'NEW'} candidate")

        # Zapfilment skip (keep test-mode DB writes as you had)
        if ship_name and 'zapfilment' in ship_name.lower():
            logging.info(f"[TEST] {tc_id} shipment_name contains 'zapfilment': setting MRN to Zappies and skipping")
            cursor.execute(
                "UPDATE shipment_boxes SET mrn=%s, requested=1, done=1 WHERE trackingId=%s",
                ('Zappies', tc_id)
            )
            conn.commit()
            continue

        # Load DPD request payload
        try:
            payload = json.loads(r['dpd_request']) if isinstance(r['dpd_request'], str) else r['dpd_request']
        except Exception as e:
            logging.error(f"[TEST] Invalid JSON for {tc_id}: {e}")
            continue

        # AMAZON CANCELLED (keep test-mode DB writes as you had)
        status = get_amazon_shipment_status(tc_id)
        if status and status.upper() == 'CANCELLED':
            logging.info(f"[TEST] {tc_id} is CANCELLED: marking requested and skipping")
            cursor.execute(
                "UPDATE shipment_boxes SET mrn=%s, requested=1, done=1 WHERE trackingId=%s",
                ('CANCELLED', tc_id)
            )
            cursor.execute(
                "UPDATE amazon_shipments SET shipment_status='CANCELLED' WHERE shipment_confirmation_id=%s",
                (conf_id,)
            )
            conn.commit()
            continue

        # Only include in test export if seen in GB
        if not _seen_in_uk(tc_id):
            logging.info(f"[TEST] {tc_id} never scanned in GB – skipping in test export")
            continue

        # Parse customsInvoiceDate
        try:
            date_str = payload[0]['order']['parcels'][0]['international']['customsInvoiceDate']
            invoice_dt = datetime.strptime(date_str, '%Y%m%d').date()
        except Exception as e:
            logging.error(f"[TEST] Error parsing JSON for {conf_id}: {e}")
            continue

        data.append({
            'shipment_confirmation_id': conf_id,
            'shipment_name': ship_name,
            'trackingId': tc_id,
            'customsInvoiceDate': invoice_dt
        })

    if not data:
        logging.info('[TEST] No valid (non-cancelled) records to export. Exiting job.')
        cursor.close()
        conn.close()
        return

    # Build and write Excel for test
    df = pd.DataFrame(data)
    test_output = os.path.join(os.getcwd(), 'dpd_tracking_dates_test.xlsx')
    with pd.ExcelWriter(test_output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='DPD Requests Test')
    logging.info(f'[TEST] Exported {len(df)} rows to {test_output}')

    # Send test email (subject/body unchanged)
    subject = '[TEST] DPD MRN Request with Customs Invoice Dates'
    body    = 'This is a test run. Attached are the tracking IDs with their customs invoice dates.'
    send_email(subject, body, test_output, to_email=TEST_TO_EMAIL, cc_email=TEST_CC_EMAIL)

    cursor.close()
    conn.close()


if __name__ == '__main__':
    setup_logging()
    try:
        weekly_request_job()
        # weekly_request_job()
    except Exception as e:
        logging.exception(f'Job failed: {e}')
        sys.exit(1)
