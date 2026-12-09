"""Apply the idempotent user-table migration required by the login overhaul."""

import argparse
from pathlib import Path

import mysql.connector

from database import db_config_from_env, load_env_file


COLUMNS = {
    "must_change_password": (
        "ALTER TABLE users "
        "ADD COLUMN must_change_password TINYINT(1) NOT NULL DEFAULT 1 AFTER role"
    ),
    "password_changed_at": (
        "ALTER TABLE users "
        "ADD COLUMN password_changed_at DATETIME NULL AFTER must_change_password"
    ),
    "is_active": (
        "ALTER TABLE users "
        "ADD COLUMN is_active TINYINT(1) NOT NULL DEFAULT 1 AFTER password_changed_at"
    ),
}


def existing_columns(cursor):
    cursor.execute(
        """
        SELECT COLUMN_NAME
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'users'
        """
    )
    return {row["COLUMN_NAME"] for row in cursor.fetchall()}


def assert_single_superuser(cursor):
    cursor.execute("SELECT COUNT(*) AS count FROM users WHERE role = 2")
    count = int(cursor.fetchone()["count"])
    if count != 1:
        raise RuntimeError(
            f"Expected exactly one role-2 superuser, found {count}. "
            "Resolve roles before enabling PII access."
        )
    print("Verified exactly one role-2 superuser.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply missing columns. Without this flag, only show the migration plan.",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[1]
    load_env_file(repo_root / ".env")
    conn = mysql.connector.connect(**db_config_from_env())
    cursor = None

    try:
        cursor = conn.cursor(dictionary=True)
        assert_single_superuser(cursor)
        present = existing_columns(cursor)
        missing = [name for name in COLUMNS if name not in present]

        if not missing:
            print("Login security schema is already up to date.")
            return

        print("Missing users columns: " + ", ".join(missing))
        if not args.apply:
            print("No changes made. Run again with --apply to migrate.")
            return

        for name in missing:
            print(f"Adding users.{name}")
            cursor.execute(COLUMNS[name])
        conn.commit()
        print("Login security migration complete.")
        if "must_change_password" in missing:
            print("All existing users must choose a new password after their next login.")
    finally:
        if cursor is not None:
            cursor.close()
        conn.close()


if __name__ == "__main__":
    main()
