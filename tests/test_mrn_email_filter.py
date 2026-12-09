from email.message import EmailMessage

from current_app.mrn_email_filter import sender_is_allowed


ALLOWED = "contact-1@example.test"


def message_from(value=None):
    message = EmailMessage()
    if value is not None:
        message["From"] = value
    return message


def test_allows_exact_dpd_sender_with_display_name():
    message = message_from(f"DPD Duty and VAT <{ALLOWED}>")

    assert sender_is_allowed(message, ALLOWED)


def test_sender_comparison_is_case_insensitive():
    message = message_from("contact-1@example.test")

    assert sender_is_allowed(message, ALLOWED)


def test_rejects_other_sender():
    message = message_from("contact-2@example.test")

    assert not sender_is_allowed(message, ALLOWED)


def test_rejects_address_containing_allowed_sender_as_text():
    message = message_from(f"{ALLOWED}.attacker@example.com")

    assert not sender_is_allowed(message, ALLOWED)


def test_rejects_missing_from_header():
    assert not sender_is_allowed(message_from(), ALLOWED)
