import os
import sys
import logging
from contextlib import contextmanager

from app import app
from amazon_cases import backfill_cases_from_imap_messages
from db import execute_query
from imap_sync import sync_gmail_imap


LOCK_FILE = "sync_amazon_mail.lock"


@contextmanager
def simple_lock(lock_file):
    if os.path.exists(lock_file):
        raise RuntimeError("Sync already running.")

    with open(lock_file, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))

    try:
        yield
    finally:
        try:
            os.remove(lock_file)
        except FileNotFoundError:
            pass


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s: %(message)s"
    )

    with app.app_context():
        with simple_lock(LOCK_FILE):
            gmail_label = app.config.get("GMAIL_LABEL", os.getenv("GMAIL_LABEL", "Amazon"))

            logging.info("Starting Amazon email sync")
            inserted = sync_gmail_imap(
                folder="INBOX",
                gmail_label=gmail_label,
                limit=1000
            )
            logging.info("Synced %s new emails", inserted)

            linked = backfill_cases_from_imap_messages(limit=5000)
            logging.info("Backfilled/linked %s case emails", linked)

            execute_query("""
                UPDATE cases c
                SET c.last_activity_at = (
                    SELECT MAX(m.received_at)
                    FROM case_emails ce
                    JOIN imap_messages m ON m.uid = ce.message_uid
                    WHERE ce.case_id = c.id
                )
                WHERE EXISTS (
                    SELECT 1
                    FROM case_emails ce
                    WHERE ce.case_id = c.id
                )
            """)

            logging.info("Amazon email sync complete")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        logging.exception("Amazon email sync failed: %s", e)
        sys.exit(1)
