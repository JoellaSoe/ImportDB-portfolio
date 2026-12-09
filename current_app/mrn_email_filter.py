from email.utils import parseaddr


def sender_is_allowed(message, allowed_sender: str) -> bool:
    """Return True only when the message has the exact allowed From address."""
    sender = parseaddr(message.get("From", ""))[1].strip().casefold()
    return bool(sender) and sender == allowed_sender.strip().casefold()
