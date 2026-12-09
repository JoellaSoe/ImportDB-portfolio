#!/usr/bin/env python3
import imaplib
import email
import os
import time
import dotenv
from dotenv import load_dotenv
load_dotenv()
dotenv_path = os.path.join(os.path.dirname(__file__), '.env')

# Load your App-Password into the env-var APP_PASSWORD
USERNAME      = os.getenv('EMAIL_USER', 'operations@example.test')
APP_PASSWORD  = os.getenv('APP_PASSWORD')             # ← your 16-char “mrn” app password
IMAP_HOST     = os.getenv('IMAP_HOST', 'imap.gmail.com')
DOWNLOAD_DIR  = os.path.join(os.getcwd(), 'mrn')
POLL_INTERVAL = int(os.getenv('POLL_INTERVAL_SECONDS', '60'))

def download_pdf_from_email(msg, download_folder):
    for part in msg.walk():
        if part.get_content_maintype() == 'multipart': continue
        if part.get('Content-Disposition') is None:      continue
        fn = part.get_filename() or ''
        if fn.lower().endswith('.pdf'):
            path = os.path.join(download_folder, fn)
            with open(path, 'wb') as f:
                f.write(part.get_payload(decode=True))
            print(f"Downloaded: {path}")

def process_inbox(mail, download_folder):
    mail.select('INBOX')
    typ, data = mail.search(None, 'UNSEEN')
    if typ != 'OK': return
    for num in data[0].split():
        typ, msg_data = mail.fetch(num, '(RFC822)')
        raw = msg_data[0][1]
        msg = email.message_from_bytes(raw)
        download_pdf_from_email(msg, download_folder)
        mail.store(num, '+FLAGS', '\\Seen')

def main():
    if not os.path.isdir(DOWNLOAD_DIR):
        os.makedirs(DOWNLOAD_DIR)

    while True:
        try:
            mail = imaplib.IMAP4_SSL(IMAP_HOST)
            mail.login(USERNAME, APP_PASSWORD)
            print(f"[{time.strftime('%Y-%m-%d %H:%M')}] IMAP login successful")
            process_inbox(mail, DOWNLOAD_DIR)
            mail.logout()
        except Exception as e:
            print("Error during IMAP cycle:", e)
        time.sleep(POLL_INTERVAL)

if __name__ == '__main__':
    main()
