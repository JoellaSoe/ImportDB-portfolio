"""CSV export query construction, background jobs, and saved job status."""

import csv
from datetime import datetime
import json
import logging
import os
import re
import time

from flask import current_app
import mysql.connector

from product_inventory import PRODUCT_INVENTORY_FIELDS


JOIN_FIELD_MAP = {
    # Joins directly to ProductInfo (aliased as 'main')
    'catalog': {
        'alias': 'cat',
        'base': 'main',
        'local_field': 'ASIN',
        'foreign_field': 'asin',
        'join_type': 'LEFT JOIN'
    },
    'skus': {
        'alias': 'sk',
        'base': 'main',
        'local_field': 'ASIN',
        'foreign_field': 'asin',
        'join_type': 'LEFT JOIN'
    },
    # Tables joining via skus
    'inventory_am': {
        'alias': 'inv',
        'base': 'skus',
        'local_field': 'sku_id',
        'foreign_field': 'sku_id',
        'join_type': 'LEFT JOIN'
    },
    'fees_estimates': {
        'alias': 'fe',
        'base': 'skus',
        'local_field': 'sku_id',
        'foreign_field': 'sku_id',
        'join_type': 'LEFT JOIN'
    },
    'offers': {
        'alias': 'of',
        'base': 'skus',
        'local_field': 'sku_id',
        'foreign_field': 'sku_id',
        'join_type': 'LEFT JOIN'
    },
    'order_metrics': {
        'alias': 'om',
        'base': 'skus',
        'local_field': 'sku_id',
        'foreign_field': 'sku_id',
        'join_type': 'LEFT JOIN'
    },
    # Join to Inventory (capital I) using ProductInfo's inventory_item_id
    'Inventory': {
        'alias': 'invt',
        'base': 'main',
        'local_field': 'inventory_item_id',
        'foreign_field': 'inventory_item_id',
        'join_type': 'LEFT JOIN'
    },
    'ProductInventory': {
        'alias': 'pinv',
        'base': 'main',
        'local_field': 'idProductInfo',
        'foreign_field': 'idProductInfo',
        'join_type': 'LEFT JOIN'
    },
    'ProductInventory_Audit': {
        'alias': 'pinva',
        'base': 'main',
        'local_field': 'idProductInfo',
        'foreign_field': 'idProductInfo',
        'join_type': 'LEFT JOIN'
    },
    # Additional tables (assume 'main' is ProductInfo)
    'AmazonImages': {
        'alias': 'ai',
        'base': 'main',
        'local_field': 'ASIN',
        'foreign_field': 'ASIN',
        'join_type': 'LEFT JOIN'
    },
    # Example: If ReceivedProducts links to ProductInfo via idProductInfo
    'ReceivedProducts': {
        'alias': 'rp',
        'base': 'main',
        'local_field': 'idProductInfo',
        'foreign_field': 'idProductInfo',
        'join_type': 'LEFT JOIN'
    },
    # Then if Shipments join via shipment_id found in ReceivedProducts:
    'Shipments': {
        'alias': 'ship',
        'base': 'ReceivedProducts',
        'local_field': 'shipment_id',
        'foreign_field': 'shipment_id',
        'join_type': 'LEFT JOIN'
    },
    # Audit tables
    'Inventory_Audit': {
        'alias': 'inva',
        'base': 'Inventory',  # joins to the Inventory table above
        'local_field': 'inventory_item_id',
        'foreign_field': 'inventory_item_id',
        'join_type': 'LEFT JOIN'
    },
    'ProductInfo_Audit': {
        'alias': 'pia',
        'base': 'main',
        'local_field': 'idProductInfo',
        'foreign_field': 'product_id',
        'join_type': 'LEFT JOIN'
    },
    # Purchases related joins: first join PurchaseDetails to ProductInfo
    'PurchaseDetails': {
        'alias': 'pd',
        'base': 'main',
        'local_field': 'idProductInfo',
        'foreign_field': 'idProductInfo',
        'join_type': 'LEFT JOIN'
    },
    # Then join Purchases to PurchaseDetails via purchase_id
    'Purchases': {
        'alias': 'pur',
        'base': 'PurchaseDetails',
        'local_field': 'purchase_id',
        'foreign_field': 'purchase_id',
        'join_type': 'LEFT JOIN'
    },
    # ShipmentDetails joined via ProductInfo
    'ShipmentDetails': {
        'alias': 'sdets',
        'base': 'main',
        'local_field': 'idProductInfo',
        'foreign_field': 'idProductInfo',
        'join_type': 'LEFT JOIN'
    },
    # Tables for stelling data: join stellinginhoud then stellingen
    'stellinginhoud': {
        'alias': 'si',
        'base': 'main',
        'local_field': 'idProductInfo',
        'foreign_field': 'idProductInfo',
        'join_type': 'LEFT JOIN'
    },
    'stellinginhoud_audit': {
        'alias': 'sia',
        'base': 'stellinginhoud',
        'local_field': 'id',
        'foreign_field': 'stellinginhoud_id',
        'join_type': 'LEFT JOIN'
    },
    'stellingen': {
        'alias': 'st',
        'base': 'stellinginhoud',
        'local_field': 'StellingId',
        'foreign_field': 'StellingId',
        'join_type': 'LEFT JOIN'
    },
    'users': {
        'alias': 'u',
        'base': 'ProductInfo_Audit',
        'local_field': 'user_id',
        'foreign_field': 'id',
        'join_type': 'LEFT JOIN'
    },
    'amazon_shipments': {
        'alias': 'ash',
        'base': 'ReceivedProducts',
        'local_field': 'shipment_id',
        'foreign_field': 'shipment_id',
        'join_type': 'LEFT JOIN'
    },
    'Invoices': {
        'alias': 'ivo',
        'base': 'InvoiceItems',
        'local_field': 'invoice_id',
        'foreign_field': 'invoice_id',
        'join_type': 'LEFT JOIN'
    },
    'InvoiceItems': {
        'alias': 'ii',
        'base': 'main',
        'local_field': 'idProductInfo',
        'foreign_field': 'idProductInfo',
        'join_type': 'LEFT JOIN'
    },
    'shipment_boxes': {
    'alias': 'sb',
    'base': 'amazon_shipments',
    'local_field': 'shipment_confirmation_id',
    'foreign_field': 'shipment_confirmation_id',
    'join_type': 'LEFT JOIN'
    },
    'shipment_boxes_history': {
        'alias': 'sbh',
        'base': 'amazon_shipments',
        'local_field': 'shipment_confirmation_id',
        'foreign_field': 'shipment_confirmation_id',
        'join_type': 'LEFT JOIN'
    },
    'shipment_items': {
        'alias': 'sitem',
        'base': 'amazon_shipments',
        'local_field': 'shipment_confirmation_id',
        'foreign_field': 'shipment_confirmation_id',
        'join_type': 'LEFT JOIN'
    },
    'keepa_csv_points': {
        'alias': 'kcp',
        'base': 'main',
        'local_field': 'ASIN',
        'foreign_field': 'ASIN',
        'join_type': 'LEFT JOIN'
    }
}


EXPORT_FOLDER = os.path.join("static", "exports", "csv_jobs")


EXPORT_STATUS_FOLDER = os.path.join(EXPORT_FOLDER, "status")


def get_export_base_folder():
    return os.path.join(
        current_app.root_path,
        "static",
        "exports",
        "csv_jobs"
    )


def get_export_status_folder():
    return os.path.join(get_export_base_folder(), "status")


def ensure_export_folders():
    os.makedirs(get_export_base_folder(), exist_ok=True)
    os.makedirs(get_export_status_folder(), exist_ok=True)


def get_status_path(job_id):
    return os.path.join(get_export_status_folder(), f"{job_id}.json")


def get_export_file_path(filename):
    return os.path.join(get_export_base_folder(), filename)


def list_csv_export_history():
    ensure_export_folders()

    history = []

    status_folder = get_export_status_folder()

    for filename in os.listdir(status_folder):
        if not filename.endswith(".json"):
            continue

        job_id = filename.replace(".json", "")
        status = read_export_status(job_id)

        if not status:
            continue

        export_filename = status.get("filename")
        file_exists = False
        file_size_mb = None

        if export_filename:
            file_path = get_export_file_path(export_filename)
            file_exists = os.path.exists(file_path)

            if file_exists:
                file_size_mb = round(os.path.getsize(file_path) / (1024 * 1024), 2)

        history.append({
            "job_id": job_id,
            "status": status.get("status"),
            "message": status.get("message"),
            "filename": export_filename,
            "download_ready": status.get("download_ready") and file_exists,
            "rows_exported": status.get("rows_exported", 0),
            "updated_at": status.get("updated_at"),
            "file_exists": file_exists,
            "file_size_mb": file_size_mb
        })

    history.sort(
        key=lambda item: item.get("updated_at") or "",
        reverse=True
    )

    return history


def write_export_status(job_id, status_data):
    ensure_export_folders()

    status_data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    final_path = get_status_path(job_id)
    temp_path = final_path + ".tmp"

    payload = json.dumps(status_data, indent=2)

    for attempt in range(5):
        try:
            with open(temp_path, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())

            os.replace(temp_path, final_path)
            return

        except PermissionError:
            time.sleep(0.1)

    logging.error(f"Could not write export status file for job {job_id}")


def read_export_status(job_id):
    path = get_status_path(job_id)

    if not os.path.exists(path):
        return None

    for attempt in range(8):
        try:
            with open(path, "r", encoding="utf-8") as f:
                content = f.read().strip()

            if not content:
                time.sleep(0.1)
                continue

            return json.loads(content)

        except PermissionError:
            time.sleep(0.1)

        except json.JSONDecodeError:
            time.sleep(0.1)

    return {
        "status": "unknown",
        "message": "Export status is temporarily unavailable. Please wait...",
        "filename": None,
        "download_ready": False,
        "rows_exported": 0
    }


def build_multiple_csv_export_query(selected_tables, selected_columns):
    columns_dict = {}
    selected_tables = list(selected_tables)

    for col in selected_columns:
        try:
            table, column = col.split('.', 1)
        except ValueError:
            raise ValueError(f"Invalid column format: {col}")

        columns_dict.setdefault(table, []).append(column)

    main_table = 'ProductInfo'
    main_alias = 'pr'

    select_clauses = []
    csv_headers = []

    for table, cols in columns_dict.items():
        alias = JOIN_FIELD_MAP.get(table, {}).get('alias', table.lower()[:2])

        for col in cols:
            output_name = f"{alias}_{col}"
            source_alias = alias
            if table == 'Inventory' and col in PRODUCT_INVENTORY_FIELDS:
                # Existing export presets keep their headers but read current
                # product stock instead of the frozen legacy Inventory columns.
                source_alias = JOIN_FIELD_MAP['ProductInventory']['alias']
                if 'ProductInventory' not in selected_tables:
                    selected_tables.append('ProductInventory')
            select_clauses.append(f"`{source_alias}`.`{col}` AS `{output_name}`")
            csv_headers.append(output_name)

    if not select_clauses:
        raise ValueError("No valid columns selected.")

    select_clause = ', '.join(select_clauses)
    from_clause = f"`active_products` AS `{main_alias}`"

    join_configs = {}

    for table in selected_tables:
        if table == main_table:
            continue

        join_config = JOIN_FIELD_MAP.get(table)

        if not join_config:
            raise ValueError(f"Cannot determine join configuration for table: {table}")

        join_configs[table] = join_config

    def ensure_base(table):
        join_config = JOIN_FIELD_MAP.get(table)
        base = join_config.get('base', 'main')

        if base != 'main' and base not in join_configs:
            base_config = JOIN_FIELD_MAP.get(base)

            if not base_config:
                raise ValueError(f"Cannot determine join configuration for base table: {base}")

            join_configs[base] = base_config
            ensure_base(base)

    for table in list(join_configs.keys()):
        ensure_base(table)

    def get_level(table):
        join_config = JOIN_FIELD_MAP.get(table)
        base = join_config.get('base', 'main')

        if base == 'main':
            return 0

        return 1 + get_level(base)

    sorted_tables = sorted(join_configs.keys(), key=lambda t: get_level(t))

    join_clauses = ""
    defined_aliases = set()

    for table in sorted_tables:
        join_config = JOIN_FIELD_MAP.get(table)
        base = join_config.get('base', 'main')

        left_alias = main_alias if base == 'main' else JOIN_FIELD_MAP.get(base)['alias']

        if join_config['alias'] in defined_aliases:
            continue

        join_clauses += (
            f" {join_config['join_type']} `{table}` AS `{join_config['alias']}` ON "
            f"`{left_alias}`.`{join_config['local_field']}` = "
            f"`{join_config['alias']}`.`{join_config['foreign_field']}`"
        )

        defined_aliases.add(join_config['alias'])

    query = f"SELECT {select_clause} FROM {from_clause} {join_clauses}"

    return query, csv_headers


def run_multiple_csv_export_job(app, job_id, selected_tables, selected_columns, preset_name=None):
    with app.app_context():
        ensure_export_folders()

        filename = build_export_filename(
            selected_tables=selected_tables,
            selected_columns=selected_columns,
            job_id=job_id,
            preset_name=preset_name
        )
        file_path = get_export_file_path(filename)

        write_export_status(job_id, {
            "status": "running",
            "message": "Export is running...",
            "filename": filename,
            "download_ready": False,
            "rows_exported": 0
        })

        conn = None
        cursor = None

        try:
            query, csv_headers = build_multiple_csv_export_query(
                selected_tables=selected_tables,
                selected_columns=selected_columns
            )

            logging.debug(f"Background CSV export query: {query}")

            use_clone = app.config.get("USE_CLONE", False)
            db_config = app.config["CLONE_DB"] if use_clone else app.config["NEW_DB"]

            conn = mysql.connector.connect(**db_config)
            cursor = conn.cursor(dictionary=True)

            cursor.execute(query)

            row_count = 0

            with open(file_path, "w", newline="", encoding="utf-8-sig") as csv_file:
                writer = csv.writer(csv_file)
                writer.writerow(csv_headers)

                while True:
                    rows = cursor.fetchmany(1000)

                    if not rows:
                        break

                    for row in rows:
                        writer.writerow([
                            row.get(header, '') for header in csv_headers
                        ])

                    row_count += len(rows)

                    write_export_status(job_id, {
                        "status": "running",
                        "message": f"Export is running... {row_count} rows written",
                        "filename": filename,
                        "download_ready": False,
                        "rows_exported": row_count
                    })

            write_export_status(job_id, {
                "status": "finished",
                "message": f"Export finished. {row_count} rows exported.",
                "filename": filename,
                "download_ready": True,
                "rows_exported": row_count
            })

            logging.info(f"CSV export job {job_id} completed. Rows: {row_count}")

        except Exception as e:
            logging.error(f"CSV export job {job_id} failed: {e}")

            write_export_status(job_id, {
                "status": "failed",
                "message": str(e),
                "filename": filename,
                "download_ready": False,
                "rows_exported": 0
            })

        finally:
            try:
                if cursor:
                    cursor.close()
            except Exception as e:
                logging.warning(f"Could not close export cursor: {e}")

            try:
                if conn:
                    conn.close()
            except Exception as e:
                logging.warning(f"Could not close export DB connection: {e}")


def make_safe_filename_part(value, max_length=80):
    value = str(value or "").strip()
    value = re.sub(r"[^A-Za-z0-9_-]+", "_", value)
    value = re.sub(r"_+", "_", value)
    value = value.strip("_")

    if len(value) > max_length:
        value = value[:max_length].rstrip("_")

    return value or "export"


def build_export_filename(selected_tables, selected_columns, job_id, preset_name=None):
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    if preset_name:
        preset_part = make_safe_filename_part(preset_name, 80)
        return f"export_{preset_part}_{timestamp}_{job_id[:8]}.csv"

    table_names = [make_safe_filename_part(table, 30) for table in selected_tables]

    if len(table_names) <= 3:
        table_part = "_".join(table_names)
    else:
        table_part = "_".join(table_names[:3]) + f"_plus_{len(table_names) - 3}_more"

    column_count = len(selected_columns)

    return f"export_{table_part}_{column_count}_columns_{timestamp}_{job_id[:8]}.csv"
