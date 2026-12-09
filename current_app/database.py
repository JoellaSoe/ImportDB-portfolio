"""Export a durable, read-only description of the connected MySQL schema."""

import os
from datetime import datetime, timezone
from pathlib import Path

import mysql.connector


def load_env_file(path):
    if not path.exists():
        raise FileNotFoundError(f"Environment file not found: {path}")

    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def db_config_from_env():
    names = ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME")
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise RuntimeError(f"Missing required environment values: {', '.join(missing)}")

    return {
        "host": os.environ["DB_HOST"],
        "user": os.environ["DB_USER"],
        "password": os.environ["DB_PASSWORD"],
        "database": os.environ["DB_NAME"],
        "port": int(os.environ.get("DB_PORT", "3306")),
        "charset": "utf8mb4",
    }


def fetch_all(cursor, query, params=()):
    cursor.execute(query, params)
    return cursor.fetchall()


def sql_block(lines, sql):
    lines.extend(("", "~~~sql", sql.rstrip(), "~~~"))


def show_create(cursor, object_type, name):
    escaped_name = name.replace("`", "``")
    cursor.execute(f"SHOW CREATE {object_type} `{escaped_name}`")
    row = cursor.fetchone()
    if not row:
        return None

    preferred_keys = {
        "TABLE": ("Create Table", "Create View"),
        "VIEW": ("Create View",),
        "TRIGGER": ("SQL Original Statement",),
        "PROCEDURE": ("Create Procedure",),
        "FUNCTION": ("Create Function",),
        "EVENT": ("Create Event",),
    }
    for key in preferred_keys[object_type]:
        if row.get(key):
            return row[key]
    return None


def append_database_summary(cursor, lines):
    cursor.execute(
        """
        SELECT
            DATABASE() AS database_name,
            VERSION() AS server_version,
            @@character_set_database AS character_set,
            @@collation_database AS collation
        """
    )
    info = cursor.fetchone()
    lines.extend(
        (
            "## Database",
            "",
            f"- Name: `{info['database_name']}`",
            f"- MySQL version: `{info['server_version']}`",
            f"- Default character set: `{info['character_set']}`",
            f"- Default collation: `{info['collation']}`",
        )
    )


def append_object_inventory(cursor, lines):
    rows = fetch_all(
        cursor,
        """
        SELECT
            TABLE_NAME,
            TABLE_TYPE,
            ENGINE,
            ROW_FORMAT,
            TABLE_COLLATION,
            TABLE_COMMENT
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = DATABASE()
        ORDER BY TABLE_TYPE, TABLE_NAME
        """,
    )
    lines.extend(("", "## Object Inventory", ""))
    if not rows:
        lines.append("No tables or views found.")
        return

    lines.extend(
        (
            "| Name | Type | Engine | Row format | Collation | Comment |",
            "| --- | --- | --- | --- | --- | --- |",
        )
    )
    for row in rows:
        values = [
            row["TABLE_NAME"],
            row["TABLE_TYPE"],
            row["ENGINE"] or "",
            row["ROW_FORMAT"] or "",
            row["TABLE_COLLATION"] or "",
            (row["TABLE_COMMENT"] or "").replace("|", "\\|"),
        ]
        lines.append("| " + " | ".join(str(value) for value in values) + " |")


def append_relationships(cursor, lines):
    rows = fetch_all(
        cursor,
        """
        SELECT
            kcu.CONSTRAINT_NAME,
            kcu.TABLE_NAME,
            GROUP_CONCAT(kcu.COLUMN_NAME ORDER BY kcu.ORDINAL_POSITION) AS columns_used,
            kcu.REFERENCED_TABLE_NAME,
            GROUP_CONCAT(
                kcu.REFERENCED_COLUMN_NAME ORDER BY kcu.ORDINAL_POSITION
            ) AS referenced_columns,
            rc.UPDATE_RULE,
            rc.DELETE_RULE
        FROM information_schema.KEY_COLUMN_USAGE kcu
        JOIN information_schema.REFERENTIAL_CONSTRAINTS rc
          ON rc.CONSTRAINT_SCHEMA = kcu.CONSTRAINT_SCHEMA
         AND rc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME
         AND rc.TABLE_NAME = kcu.TABLE_NAME
        WHERE kcu.CONSTRAINT_SCHEMA = DATABASE()
          AND kcu.REFERENCED_TABLE_NAME IS NOT NULL
        GROUP BY
            kcu.CONSTRAINT_NAME,
            kcu.TABLE_NAME,
            kcu.REFERENCED_TABLE_NAME,
            rc.UPDATE_RULE,
            rc.DELETE_RULE
        ORDER BY kcu.TABLE_NAME, kcu.CONSTRAINT_NAME
        """,
    )
    lines.extend(("", "## Foreign-Key Relationships", ""))
    if not rows:
        lines.append("No foreign keys found.")
        return

    lines.extend(
        (
            "| Constraint | From | To | On update | On delete |",
            "| --- | --- | --- | --- | --- |",
        )
    )
    for row in rows:
        source = f"`{row['TABLE_NAME']}({row['columns_used']})`"
        target = f"`{row['REFERENCED_TABLE_NAME']}({row['referenced_columns']})`"
        lines.append(
            f"| `{row['CONSTRAINT_NAME']}` | {source} | {target} | "
            f"{row['UPDATE_RULE']} | {row['DELETE_RULE']} |"
        )


def append_table_definitions(cursor, lines):
    rows = fetch_all(
        cursor,
        """
        SELECT TABLE_NAME
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_TYPE = 'BASE TABLE'
        ORDER BY TABLE_NAME
        """,
    )
    lines.extend(("", "## Table Definitions"))
    for row in rows:
        name = row["TABLE_NAME"]
        lines.extend(("", f"### `{name}`"))
        ddl = show_create(cursor, "TABLE", name)
        if ddl:
            sql_block(lines, ddl + ";")
        else:
            lines.extend(("", "Definition unavailable to the connected user."))


def append_views(cursor, lines):
    rows = fetch_all(
        cursor,
        """
        SELECT TABLE_NAME, IS_UPDATABLE, CHECK_OPTION, SECURITY_TYPE
        FROM information_schema.VIEWS
        WHERE TABLE_SCHEMA = DATABASE()
        ORDER BY TABLE_NAME
        """,
    )
    lines.extend(("", "## Views"))
    if not rows:
        lines.extend(("", "No views found."))
        return

    for row in rows:
        name = row["TABLE_NAME"]
        lines.extend(
            (
                "",
                f"### `{name}`",
                "",
                f"Updatable: `{row['IS_UPDATABLE']}`; "
                f"check option: `{row['CHECK_OPTION']}`; "
                f"security: `{row['SECURITY_TYPE']}`.",
            )
        )
        ddl = show_create(cursor, "VIEW", name)
        if ddl:
            sql_block(lines, ddl + ";")


def append_triggers(cursor, lines):
    rows = fetch_all(
        cursor,
        """
        SELECT TRIGGER_NAME, EVENT_OBJECT_TABLE, ACTION_TIMING, EVENT_MANIPULATION
        FROM information_schema.TRIGGERS
        WHERE TRIGGER_SCHEMA = DATABASE()
        ORDER BY EVENT_OBJECT_TABLE, TRIGGER_NAME
        """,
    )
    lines.extend(("", "## Triggers"))
    if not rows:
        lines.extend(("", "No triggers found."))
        return

    for row in rows:
        name = row["TRIGGER_NAME"]
        lines.extend(
            (
                "",
                f"### `{name}`",
                "",
                f"Table: `{row['EVENT_OBJECT_TABLE']}`; timing: "
                f"`{row['ACTION_TIMING']} {row['EVENT_MANIPULATION']}`.",
            )
        )
        ddl = show_create(cursor, "TRIGGER", name)
        if ddl:
            sql_block(lines, ddl + ";")


def append_routines(cursor, lines):
    rows = fetch_all(
        cursor,
        """
        SELECT ROUTINE_NAME, ROUTINE_TYPE, DATA_TYPE, SECURITY_TYPE, SQL_DATA_ACCESS,
               IS_DETERMINISTIC, ROUTINE_COMMENT
        FROM information_schema.ROUTINES
        WHERE ROUTINE_SCHEMA = DATABASE()
        ORDER BY ROUTINE_TYPE, ROUTINE_NAME
        """,
    )
    lines.extend(("", "## Stored Routines"))
    if not rows:
        lines.extend(("", "No stored procedures or functions found."))
        return

    for row in rows:
        name = row["ROUTINE_NAME"]
        routine_type = row["ROUTINE_TYPE"]
        lines.extend(
            (
                "",
                f"### `{name}` ({routine_type.lower()})",
                "",
                f"Returns: `{row['DATA_TYPE'] or 'n/a'}`; security: "
                f"`{row['SECURITY_TYPE']}`; data access: `{row['SQL_DATA_ACCESS']}`; "
                f"deterministic: `{row['IS_DETERMINISTIC']}`.",
            )
        )
        if row["ROUTINE_COMMENT"]:
            lines.extend(("", f"Comment: {row['ROUTINE_COMMENT']}"))
        ddl = show_create(cursor, routine_type, name)
        if ddl:
            sql_block(lines, ddl + ";")
        else:
            lines.extend(("", "Definition unavailable to the connected user."))


def append_events(cursor, lines):
    rows = fetch_all(
        cursor,
        """
        SELECT EVENT_NAME, STATUS, EVENT_TYPE, EXECUTE_AT, INTERVAL_VALUE,
               INTERVAL_FIELD, STARTS, ENDS, ON_COMPLETION
        FROM information_schema.EVENTS
        WHERE EVENT_SCHEMA = DATABASE()
        ORDER BY EVENT_NAME
        """,
    )
    lines.extend(("", "## Scheduled Events"))
    if not rows:
        lines.extend(("", "No scheduled events found."))
        return

    for row in rows:
        name = row["EVENT_NAME"]
        lines.extend(("", f"### `{name}`", ""))
        details = "; ".join(
            f"{key.lower()}: `{row[key]}`"
            for key in (
                "STATUS",
                "EVENT_TYPE",
                "EXECUTE_AT",
                "INTERVAL_VALUE",
                "INTERVAL_FIELD",
                "STARTS",
                "ENDS",
                "ON_COMPLETION",
            )
            if row[key] is not None
        )
        lines.append(details + ".")
        ddl = show_create(cursor, "EVENT", name)
        if ddl:
            sql_block(lines, ddl + ";")
        else:
            lines.extend(("", "Definition unavailable to the connected user."))


def build_report(cursor):
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    lines = [
        "# Database Schema Reference",
        "",
        f"Generated at `{generated_at}` by `current_app/database.py`.",
        "This report contains schema metadata and definitions only, never table rows or credentials.",
        "Regenerate it after every schema change.",
        "",
    ]
    append_database_summary(cursor, lines)
    append_object_inventory(cursor, lines)
    append_relationships(cursor, lines)
    append_table_definitions(cursor, lines)
    append_views(cursor, lines)
    append_triggers(cursor, lines)
    append_routines(cursor, lines)
    append_events(cursor, lines)
    lines.append("")
    return "\n".join(lines)


def main():
    repo_root = Path(__file__).resolve().parents[1]
    load_env_file(repo_root / ".env")
    output_path = repo_root / "docs" / "database_schema.md"

    conn = mysql.connector.connect(**db_config_from_env())
    cursor = None
    try:
        cursor = conn.cursor(dictionary=True)
        report = build_report(cursor)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(report, encoding="utf-8", newline="\n")
    finally:
        if cursor is not None:
            cursor.close()
        conn.close()

    print(f"Schema report written to: {output_path}")
    print("No database changes were made.")


if __name__ == "__main__":
    main()
