#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import io
import time
import logging
import imaplib
import email
import importlib.util
import psutil
from typing import Optional, Dict
from email.policy import default
from dotenv import load_dotenv, find_dotenv
import pandas as pd
from db_script import Database
from mrn_email_filter import sender_is_allowed

# ────────────────────────────────────────────────────────────────────────────────
# Environment / Config
# ────────────────────────────────────────────────────────────────────────────────
dotenv_path = find_dotenv()
if dotenv_path:
    load_dotenv(dotenv_path)
else:
    logging.warning('No .env file found; using system environment variables')

USERNAME             = os.getenv('EMAIL_USER')
APP_PASSWORD         = os.getenv('APP_PASSWORD')
IMAP_HOST            = os.getenv('IMAP_HOST', 'imap.gmail.com')
POLL_INTERVAL        = int(os.getenv('POLL_INTERVAL_SECONDS', '60'))
MRN_ALLOWED_SENDER   = os.getenv(
    'MRN_ALLOWED_SENDER',
    'contact-1@example.test',
).strip().casefold()

# Project root & DB
_current_dir = os.path.dirname(os.path.realpath(__file__))
project_root = os.getenv('PROJECT_ROOT', os.path.dirname(_current_dir))

DB = Database({
    'host':     os.getenv('DB_HOST'),
    'user':     os.getenv('DB_USER'),
    'password': os.getenv('DB_PASSWORD'),
    'database': os.getenv('DB_NAME'),
    'port':     int(os.getenv('DB_PORT', '3306'))
})

# ────────────────────────────────────────────────────────────────────────────────
# Amazon SP-API dynamic import
# ────────────────────────────────────────────────────────────────────────────────
amazon_path = os.path.join(project_root, 'apis', 'api', 'amazon.py')
if not os.path.isfile(amazon_path):
    logging.error(f"amazon.py not found at {amazon_path}")
    raise FileNotFoundError(f"Cannot find amazon.py at {amazon_path}")

spec = importlib.util.spec_from_file_location('amazon', amazon_path)
amazon_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(amazon_module)
AmazonAPI = amazon_module.AmazonAPI


def setup_amazon_api():
    lwa_client_id     = os.getenv('AMAZON_CLIENT_ID')
    lwa_client_secret = os.getenv('AMAZON_CLIENT_SECRET')
    refresh_token     = os.getenv('AMAZON_REFRESH_TOKEN')
    seller_id_europe  = os.getenv('AMAZON_SELLER_ID_EUROPE', None)

    missing = [k for k in ('AMAZON_CLIENT_ID','AMAZON_CLIENT_SECRET','AMAZON_REFRESH_TOKEN')
               if not os.getenv(k)]
    if missing:
        raise RuntimeError(f"Missing Amazon credentials in .env: {missing}")

    return AmazonAPI(
        lwa_client_id,
        lwa_client_secret,
        refresh_token,
        seller_id_europe
    )


amazon_api = setup_amazon_api()

# ────────────────────────────────────────────────────────────────────────────────
# Logging
# ────────────────────────────────────────────────────────────────────────────────
def setup_logging():
    logging.basicConfig(
        level=logging.DEBUG,
        format='%(asctime)s - %(levelname)s - %(message)s'
    )
    logging.debug(f"IMAP user={USERNAME}")


# ────────────────────────────────────────────────────────────────────────────────
# Helpers: Amazon status + MRN parsing + DB updates (status-aware)
# ────────────────────────────────────────────────────────────────────────────────
def get_amazon_shipment_status(tracking_id: str) -> Optional[str]:
    """
    Resolve the Amazon inbound shipment status given a trackingId.
    Returns a status string (e.g., 'CANCELLED') or None if unavailable.
    """
    try:
        conf = DB.fetch_one(
            "SELECT shipment_confirmation_id FROM shipment_boxes WHERE trackingId=%s",
            (tracking_id,)
        )
        if not conf:
            logging.error(f"No shipment_confirmation_id for {tracking_id}")
            return None
        confirmation_id = conf['shipment_confirmation_id']

        row = DB.fetch_one(
            "SELECT plan_id, shipment_id FROM amazon_shipments WHERE shipment_confirmation_id=%s",
            (confirmation_id,)
        )
        if not row:
            logging.error(f"No amazon_shipments for confirmation_id {confirmation_id}")
            return None

        endpoint = (
            f"inbound/fba/2024-03-20/"
            f"inboundPlans/{row['plan_id']}/shipments/{row['shipment_id']}"
        )
        response = amazon_api.get(endpoint)
        payload  = response.get('payload', response) if isinstance(response, dict) else response
        status   = None
        if isinstance(payload, dict):
            status = payload.get('shipmentStatus') or payload.get('status')
        if not status:
            logging.warning(f"No status in payload for {endpoint}: {payload}")
        return status
    except Exception as e:
        logging.error(f"Error fetching status for {tracking_id}: {e}")
        return None


def extract_mrns_from_text(text: str) -> Dict[str, str]:
    """
    Extract pairs like 'TRACKINGID: MRN' from arbitrary text.
    """
    pattern = re.compile(r"\b([A-Za-z0-9-]+)\s*[:\t,;]\s*([A-Za-z0-9 \-]+)\b")
    return {t: m for t, m in pattern.findall(text)}


def mark_received_by_conf(conf_id: str, mrn_value: str):
    DB.execute_query(
        """
        UPDATE shipment_boxes
           SET mrn=%s,
               requested=1,
               mrn_status='RECEIVED',
               mrn_received_at=NOW(),
               last_checked_at=NOW()
         WHERE shipment_confirmation_id=%s
        """,
        (mrn_value, conf_id)
    )


def mark_received_by_tracking(tracking_id: str, mrn_value: str):
    DB.execute_query(
        """
        UPDATE shipment_boxes
           SET mrn=%s,
               requested=1,
               mrn_status='RECEIVED',
               mrn_received_at=NOW(),
               last_checked_at=NOW()
         WHERE trackingId=%s
        """,
        (mrn_value, tracking_id)
    )


def mark_cancelled_by_conf(conf_id: str):
    DB.execute_query(
        """
        UPDATE shipment_boxes
           SET mrn='CANCELLED',
               requested=1,
               mrn_status='CANCELLED',
               mrn_received_at=NOW(),
               last_checked_at=NOW()
         WHERE shipment_confirmation_id=%s
        """,
        (conf_id,)
    )
    DB.execute_query(
        "UPDATE amazon_shipments SET shipment_status='CANCELLED' WHERE shipment_confirmation_id=%s",
        (conf_id,)
    )


def mark_cancelled_by_tracking(tracking_id: str):
    # Flip boxes first
    DB.execute_query(
        """
        UPDATE shipment_boxes
           SET mrn='CANCELLED',
               requested=1,
               mrn_status='CANCELLED',
               mrn_received_at=NOW(),
               last_checked_at=NOW()
         WHERE trackingId=%s
        """,
        (tracking_id,)
    )
    # Also try marking the linked amazon_shipment if available
    conf = DB.fetch_one(
        "SELECT shipment_confirmation_id FROM shipment_boxes WHERE trackingId=%s",
        (tracking_id,)
    )
    if conf and conf.get('shipment_confirmation_id'):
        DB.execute_query(
            "UPDATE amazon_shipments SET shipment_status='CANCELLED' WHERE shipment_confirmation_id=%s",
            (conf['shipment_confirmation_id'],)
        )


def mark_pending_by_conf(conf_id: str):
    DB.execute_query(
        """
        UPDATE shipment_boxes
           SET requested=0,
               mrn_status='PENDING',
               last_checked_at=NOW()
         WHERE shipment_confirmation_id=%s
        """,
        (conf_id,)
    )


def mark_pending_by_tracking(tracking_id: str):
    DB.execute_query(
        """
        UPDATE shipment_boxes
           SET requested=0,
               mrn_status='PENDING',
               last_checked_at=NOW()
         WHERE trackingId=%s
        """,
        (tracking_id,)
    )


# ────────────────────────────────────────────────────────────────────────────────
# Email processing
# ────────────────────────────────────────────────────────────────────────────────
def process_excel_attachments(msg, mail, num) -> bool:
    """
    Parse any Excel attachments and update MRNs.
    Returns True if we did at least one DB update, False otherwise.
    """
    processed = False

    for part in msg.iter_attachments():
        fn = (part.get_filename() or '').lower()
        if not fn.endswith(('.xls', '.xlsx', '.xlsm', '.xlsb')):
            continue

        try:
            df = (
                pd.read_excel(io.BytesIO(part.get_payload(decode=True)), dtype=str)
                  .rename(columns=lambda c: (c or '').strip())
                  .fillna('')
            )
        except Exception as e:
            logging.error(f"Could not read Excel {fn}: {e}")
            continue

        required = {'trackingId', 'customsInvoiceDate'}
        mrn_cols = [col for col in df.columns if 'mrn' in col.strip().lower()]

        if not mrn_cols:
            missing = required | {'MRN'} - set(df.columns)
            logging.error(f"{fn}: missing columns {missing!r}, skipping attachment")
            continue
        mrn_col = mrn_cols[0]

        if not required.issubset(df.columns):
            missing = required - set(df.columns)
            logging.error(f"{fn}: missing columns {missing!r}, skipping attachment")
            continue


        for _, row in df.iterrows():
            raw_conf_id = row.get('shipment_confirmation_id', '').strip()
            tracking = row['trackingId'].strip()
            mrn_raw  = row[mrn_col].strip()
            mrn_norm = mrn_raw.lower()

            # Real MRN present?
            conf_id = raw_conf_id
            if not conf_id:
                db_row = DB.fetch_one(
                    "SELECT shipment_confirmation_id FROM shipment_boxes WHERE trackingId=%s",
                    (tracking,)
                )
                if db_row and db_row.get('shipment_confirmation_id'):
                    conf_id = db_row['shipment_confirmation_id']
                    logging.info(f"{tracking}: recovered conf_id={conf_id} from DB")
                else:
                    logging.warning(f"{tracking}: no conf_id found in Excel OR DB")

            # We now have 3 cases:
            #   A) conf_id exists → use _by_conf()
            #   B) conf_id missing → fallback to _by_tracking()
            use_conf = bool(conf_id)

            if mrn_norm and mrn_norm not in (
                'parcel never received in uk', 'no data', '', 'no consignment'
            ):
                if use_conf:
                    mark_received_by_conf(conf_id, mrn_raw)
                    logging.info(f"{conf_id}/{tracking} → MRN={mrn_raw} (RECEIVED)")
                else:
                    mark_received_by_tracking(tracking, mrn_raw)
                    logging.info(f"{tracking} → MRN={mrn_raw} (RECEIVED, tracking-fallback)")
                processed = True
                continue

            status = get_amazon_shipment_status(tracking)
            is_cancelled = status and status.upper() == 'CANCELLED'

            if is_cancelled:
                if use_conf:
                    mark_cancelled_by_conf(conf_id)
                    logging.info(f"{conf_id}/{tracking} → CANCELLED")
                else:
                    mark_cancelled_by_tracking(tracking)
                    logging.info(f"{tracking} → CANCELLED (tracking-fallback)")
                processed = True
                continue

            # ────────────────────────────────────────────────
            # 4) Pending
            # ────────────────────────────────────────────────
            if use_conf:
                mark_pending_by_conf(conf_id)
                logging.info(f"{conf_id}/{tracking} → PENDING (no MRN, status={status})")
            else:
                mark_pending_by_tracking(tracking)
                logging.info(f"{tracking} → PENDING (tracking-fallback, status={status})")

            processed = True

    return processed


def process_body_emails(mail):
    """
    For each UNSEEN email in INBOX:
      1) Try Excel attachments
      2) If PDFs only → mark processed (we don't parse PDFs here)
      3) Else parse inline text for pairs like TRACKING: MRN
    Only mark the message Seen if we actually updated something.
    """
    mail.select('INBOX')
    typ, data = mail.search(None, 'UNSEEN', 'FROM', f'"{MRN_ALLOWED_SENDER}"')
    if typ != 'OK':
        return

    for num in data[0].split():
        _, msg_data = mail.fetch(num, '(RFC822)')
        msg = email.message_from_bytes(msg_data[0][1], policy=default)
        if not sender_is_allowed(msg, MRN_ALLOWED_SENDER):
            logging.warning(
                "%s: IMAP sender match failed exact From validation; skipping",
                num,
            )
            continue

        processed = False

        # 1) Try Excel attachments
        if process_excel_attachments(msg, mail, num):
            processed = True

        # 2) If no Excel, check for PDFs
        elif any((p.get_filename() or '').lower().endswith('.pdf') for p in msg.iter_attachments()):
            logging.info(f"{num}: PDF-only email, marking as read (no DB changes)")
            processed = True  # We count handling PDFs as processed so the email isn't stuck

        # 3) Otherwise, parse the body for inline MRNs
        else:
            text_parts = []
            for p in msg.walk():
                if p.get_content_type() in ('text/plain', 'text/html'):
                    try:
                        text_parts.append(p.get_payload(decode=True).decode(errors='ignore'))
                    except Exception:
                        pass
            text = ''.join(text_parts)
            if '<html' in text.lower():
                text = re.sub(r'<[^>]+>', '', text)

            extracted = extract_mrns_from_text(text)
            if extracted:
                for tracking, mrn in extracted.items():
                    mrn_norm = (mrn or '').strip().lower()

                    if not mrn_norm or mrn_norm == 'parcel never received in uk':
                        status = get_amazon_shipment_status(tracking)
                        if status and status.upper() == 'CANCELLED':
                            mark_cancelled_by_tracking(tracking)
                            logging.info(f"{tracking} → CANCELLED (inline)")
                            processed = True
                        else:
                            mark_pending_by_tracking(tracking)
                            logging.info(f"{tracking} → no MRN & status={status!r}, requested=0 (inline PENDING)")
                            processed = True
                    else:
                        mark_received_by_tracking(tracking, mrn.strip())
                        logging.info(f"{tracking} → MRN={mrn.strip()} (inline, RECEIVED)")
                        processed = True
            else:
                logging.warning(f"{num}: no matching Excel/PDF/body MRNs found; leaving UNSEEN")

        # Only mark Seen if we actually did something
        if processed:
            mail.store(num, '+FLAGS', '\\Seen')


# ────────────────────────────────────────────────────────────────────────────────
# Process control
# ────────────────────────────────────────────────────────────────────────────────
def kill_other_instances():
    current = os.getpid()
    for proc in psutil.process_iter(['pid', 'cmdline']):
        pid = proc.info['pid']
        cmd = proc.info['cmdline']
        if pid == current:
            continue
        if cmd and any('mrn_listener.py' in part for part in cmd):
            try:
                proc.kill()
                logging.info(f"Killed old mrn_listener instance: pid={pid}")
            except Exception as e:
                logging.error(f"Failed to kill pid={pid}: {e}")


# ────────────────────────────────────────────────────────────────────────────────
# Main loop
# ────────────────────────────────────────────────────────────────────────────────
def listen_for_mrns():
    if not USERNAME or not APP_PASSWORD:
        raise RuntimeError("EMAIL_USER / APP_PASSWORD is not set in your environment")
    while True:
        try:
            mail = imaplib.IMAP4_SSL(IMAP_HOST)
            mail.login(USERNAME, APP_PASSWORD)
            logging.debug("IMAP login successful")
            process_body_emails(mail)
            mail.logout()
        except Exception as e:
            logging.error(f"Listener error: {e}")
        time.sleep(POLL_INTERVAL)


if __name__ == '__main__':
    setup_logging()
    logging.info("Starting MRN listener (app-password mode)")
    kill_other_instances()
    try:
        listen_for_mrns()
    finally:
        DB.close()
