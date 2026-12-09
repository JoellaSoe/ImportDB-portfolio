"""Authentication helpers with no application or database side effects."""

import re
import time
from urllib.parse import urlsplit

import pyotp


MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128
PENDING_2FA_TTL_SECONDS = 5 * 60

COMMON_PASSWORDS = {
    "123456789012",
    "adminadminadmin",
    "changeme123!",
    "importtoys123",
    "letmeinletmein",
    "password123!",
    "qwertyqwerty",
    "welcome12345",
}


def password_strength_errors(password, username=None):
    password = password or ""
    errors = []

    if len(password) < MIN_PASSWORD_LENGTH:
        errors.append(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        errors.append(f"Use no more than {MAX_PASSWORD_LENGTH} characters.")
    if password.casefold() in COMMON_PASSWORDS:
        errors.append("Choose a less common password.")
    if username and len(username.strip()) >= 3 and username.strip().casefold() in password.casefold():
        errors.append("Do not include your username in your password.")
    if password and len(set(password)) < 4:
        errors.append("Use a less repetitive password.")

    return errors


def normalize_totp_code(value):
    return re.sub(r"[\s-]+", "", value or "")


def verify_totp(secret, code, valid_window=1):
    normalized_secret = re.sub(r"\s+", "", secret or "").upper()
    normalized_code = normalize_totp_code(code)
    if not normalized_secret or not re.fullmatch(r"\d{6}", normalized_code):
        return False

    try:
        return bool(
            pyotp.TOTP(normalized_secret).verify(
                normalized_code,
                valid_window=valid_window,
            )
        )
    except (TypeError, ValueError):
        return False


def pending_2fa_is_valid(started_at, now=None):
    try:
        started_at = float(started_at)
    except (TypeError, ValueError):
        return False

    now = time.time() if now is None else float(now)
    age = now - started_at
    return 0 <= age <= PENDING_2FA_TTL_SECONDS


def safe_next_path(value, default="/"):
    value = (value or "").strip()
    if not value:
        return default

    parsed = urlsplit(value)
    if (
        parsed.scheme
        or parsed.netloc
        or not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
    ):
        return default
    return value
