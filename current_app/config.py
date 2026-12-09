import os
from datetime import timedelta

from security import configured_secret_key, is_production

class Config:
    # Flask Configuration
    REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    SECRET_KEY = configured_secret_key()
    MAX_CONTENT_LENGTH = int(os.getenv("MAX_CONTENT_LENGTH", str(32 * 1024 * 1024)))
    SESSION_COOKIE_SECURE = is_production()
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
    SUPERUSER_TOTP_SECRET = os.getenv("SUPERUSER_TOTP_SECRET", "")
    TOTP_ISSUER = os.getenv("TOTP_ISSUER", "ImportToysDB")

    # API Configuration
    PHP_API_URL = os.environ.get('PHP_API_URL')
    API_KEY = os.environ.get('API_KEY')

    # Database Configuration
    NEW_DB = {
        "host": os.environ.get('DB_HOST'),
        "user": os.environ.get('DB_USER'),
        "password": os.environ.get('DB_PASSWORD'),
        "database": os.environ.get('DB_NAME'),
        "port": int(os.environ.get('DB_PORT', 3306))
    }

    # CLONE DATABASE (add this)
    CLONE_DB = {
        "host": os.environ.get('CLONE_DB_HOST'),
        "user": os.environ.get('CLONE_DB_USER'),
        "password": os.environ.get('CLONE_DB_PASSWORD'),
        "database": os.environ.get('CLONE_DB_NAME'),
        "port": int(os.environ.get('CLONE_DB_PORT', 3306))
    }

    # Toggle DB mode
    USE_CLONE = os.environ.get("USE_CLONE", "0") == "1"

    # Amazon SP-API Configuration
    AMAZON_CLIENT_ID = os.environ.get('AMAZON_CLIENT_ID')
    AMAZON_CLIENT_SECRET = os.environ.get('AMAZON_CLIENT_SECRET')
    AMAZON_REFRESH_TOKEN = os.environ.get('AMAZON_REFRESH_TOKEN')
    AMAZON_SELLER_ID_EUROPE = os.environ.get('AMAZON_SELLER_ID_EUROPE')
    AMAZON_SELLER_ID_AMERICAS = os.environ.get('AMAZON_SELLER_ID_AMERICAS')
    AMAZON_SELLER_ID_AUSTRALIA = os.environ.get('AMAZON_SELLER_ID_AUSTRALIA')

    # AWS Configuration
    AWS_ACCESS_KEY = os.environ.get('AWS_ACCESS_KEY')
    AWS_SECRET_KEY = os.environ.get('AWS_SECRET_KEY')
    AWS_ROLE_ARN = os.environ.get('AWS_ROLE_ARN')
