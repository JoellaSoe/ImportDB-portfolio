"""Generate a TOTP secret for the single ImportToysDB superuser."""

import argparse
import os

import pyotp


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username", help="Superuser username shown in the authenticator app")
    parser.add_argument("--issuer", default=os.getenv("TOTP_ISSUER", "ImportToysDB"))
    args = parser.parse_args()

    secret = pyotp.random_base32(length=32)
    uri = pyotp.TOTP(secret).provisioning_uri(
        name=args.username,
        issuer_name=args.issuer,
    )

    print("Add this value to the server environment as SUPERUSER_TOTP_SECRET:")
    print(secret)
    print()
    print("Add this account to your authenticator using the secret above or this URI:")
    print(uri)
    print()
    print("Do not commit either value. Store a recovery copy offline.")


if __name__ == "__main__":
    main()
