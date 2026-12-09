import os
import smtplib
from email.message import EmailMessage
from email.utils import make_msgid


def _recipient_list(value):
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def send_plain_email(to_email, subject, body, cc=None, reply_to=None):
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.getenv("SMTP_PORT", "465"))
    email_user = os.getenv("EMAIL_USER")
    app_password = os.getenv("APP_PASSWORD")

    if not email_user or not app_password:
        raise RuntimeError("SMTP credentials not configured (EMAIL_USER/APP_PASSWORD)")

    to_recipients = _recipient_list(to_email)
    cc_recipients = _recipient_list(cc)
    recipients = to_recipients + cc_recipients

    if not to_recipients:
        raise ValueError("At least one recipient is required")

    msg = EmailMessage()
    msg["From"] = email_user
    msg["To"] = ", ".join(to_recipients)
    if cc_recipients:
        msg["Cc"] = ", ".join(cc_recipients)
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Message-ID"] = make_msgid(domain=os.getenv("EMAIL_MESSAGE_ID_DOMAIN", "importtoys.local"))
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=30) as server:
        server.login(email_user, app_password)
        server.send_message(msg, from_addr=email_user, to_addrs=recipients)

    return msg["Message-ID"]
