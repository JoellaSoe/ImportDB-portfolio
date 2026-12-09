"""Audit-log writers used by products, stock, and warehouse operations."""

from datetime import date, datetime
from decimal import Decimal
import json
import logging

from flask_login import current_user

from db import execute_query


def audit_stellinginhoud(action, before_row, after_row):
    """
    action: 'INSERT','UPDATE','DELETE'
    before_row / after_row: dict of the full stellinginhoud row (or None)
    """
    row = before_row or after_row
    sh_id        = row['id']
    stelling_id  = row.get('StellingId')
    product_id   = row.get('idProductInfo')     # <-- new

    old_blob = json.dumps(before_row) if before_row else None
    new_blob = json.dumps(after_row)  if after_row  else None

    execute_query(
        """
        INSERT INTO stellinginhoud_audit
          (stellinginhoud_id, stelling_id, product_id,
           action, changed_by, old_data, new_data)
        VALUES (%s,                %s,          %s,
                %s,      %s,          %s,       %s)
        """,
        (sh_id,
         stelling_id,
         product_id,    # <-- pass it here
         action,
         current_user.username,
         old_blob,
         new_blob)
    )


def _audit_json_safe(value):
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _row_json_safe(row):
    return {key: _audit_json_safe(value) for key, value in dict(row or {}).items()}


def audit_stellinginhoud_tx(cursor, action, before_row, after_row):
    row = before_row or after_row
    if not row:
        return

    cursor.execute(
        """
        INSERT INTO stellinginhoud_audit
          (stellinginhoud_id, stelling_id, product_id,
           action, changed_by, old_data, new_data)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            row.get('id'),
            row.get('StellingId'),
            row.get('idProductInfo'),
            action,
            current_user.username if current_user.is_authenticated else 'Anonymous',
            json.dumps(_row_json_safe(before_row)) if before_row else None,
            json.dumps(_row_json_safe(after_row)) if after_row else None,
        )
    )


def log_audit(table, action, inventory_item_id=None, product_id=None, old_data=None, new_data=None):
    """
    Logs an audit record for Inventory or ProductInfo tables.

    Args:
        table (str): Name of the table being audited ('Inventory' or 'ProductInfo').
        action (str): Action performed ('INSERT', 'UPDATE', 'DELETE').
        inventory_item_id (int, optional): ID of the inventory item.
        product_id (int, optional): ID of the product.
        old_data (dict, optional): Data before the change.
        new_data (dict, optional): Data after the change.
    """
    user_id = current_user.id if current_user.is_authenticated else None
    changed_by = current_user.username if current_user.is_authenticated else 'Anonymous'

    if table == 'Inventory':
        audit_table = 'Inventory_Audit'
        data = {
            'inventory_item_id': inventory_item_id,
            'action': action,
            'user_id': user_id,
            'changed_by': changed_by,
            'old_data': json.dumps(old_data) if old_data else None,
            'new_data': json.dumps(new_data) if new_data else None
        }
    elif table == 'ProductInfo':
        audit_table = 'ProductInfo_Audit'
        data = {
            'product_id': product_id,
            'action': action,
            'user_id': user_id,
            'changed_by': changed_by,
            'old_data': json.dumps(old_data) if old_data else None,
            'new_data': json.dumps(new_data) if new_data else None
        }
    elif table == 'ProductInventory':
        audit_table = 'ProductInventory_Audit'
        data = {
            'idProductInfo': product_id,
            'action': action,
            'user_id': user_id,
            'changed_by': changed_by,
            'old_data': json.dumps(old_data) if old_data else None,
            'new_data': json.dumps(new_data) if new_data else None
        }
    else:
        logging.error(f"Unsupported table for audit app.logger: {table}")
        return

    columns = ', '.join(data.keys()) + ', changed_at'
    placeholders = ', '.join(['%s'] * len(data)) + ', CURRENT_TIMESTAMP'
    query = f"""
        INSERT INTO {audit_table} ({columns})
        VALUES ({placeholders})
    """

    params = tuple(data.values())

    try:
        logging.debug("Executing log audit query: %s", query)
        execute_query(query, params)
        logging.debug(f"Audit log inserted into {audit_table} for {table} ID {inventory_item_id or product_id}.")
    except Exception as e:
        logging.error(f"Failed to insert audit log into {audit_table}: {e}")
        raise  # Re-raise the exception to be handled by the calling function


def log_audit_tx(cursor, table, action, inventory_item_id=None, product_id=None, old_data=None, new_data=None):
    """
    Transaction-safe version of log_audit(): uses the provided cursor (no commits).
    Mirrors the existing Inventory_Audit / ProductInfo_Audit format.
    """
    user_id = current_user.id if current_user.is_authenticated else None
    changed_by = current_user.username if current_user.is_authenticated else 'Anonymous'

    if table == 'Inventory':
        audit_table = 'Inventory_Audit'
        data = {
            'inventory_item_id': inventory_item_id,
            'action': action,
            'user_id': user_id,
            'changed_by': changed_by,
            'old_data': json.dumps(old_data) if old_data else None,
            'new_data': json.dumps(new_data) if new_data else None
        }
    elif table == 'ProductInfo':
        audit_table = 'ProductInfo_Audit'
        data = {
            'product_id': product_id,
            'action': action,
            'user_id': user_id,
            'changed_by': changed_by,
            'old_data': json.dumps(old_data) if old_data else None,
            'new_data': json.dumps(new_data) if new_data else None
        }
    elif table == 'ProductInventory':
        audit_table = 'ProductInventory_Audit'
        data = {
            'idProductInfo': product_id,
            'action': action,
            'user_id': user_id,
            'changed_by': changed_by,
            'old_data': json.dumps(old_data) if old_data else None,
            'new_data': json.dumps(new_data) if new_data else None
        }
    else:
        raise ValueError(f"Unsupported table for audit: {table}")

    columns = ', '.join(data.keys()) + ', changed_at'
    placeholders = ', '.join(['%s'] * len(data)) + ', CURRENT_TIMESTAMP'
    query = f"INSERT INTO {audit_table} ({columns}) VALUES ({placeholders})"

    cursor.execute(query, tuple(data.values()))
