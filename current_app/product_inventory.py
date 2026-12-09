"""Product-level stock access and conversions to shared warehouse units."""

import logging

from flask import current_app

from db import execute_query, fetch_one, get_db
from inventory_audit import log_audit

PRODUCT_INVENTORY_FIELDS = (
    "reserved_usa",
    "GlobalUSA",
    "Amazon",
    "Zapfilment",
    "outbound",
    "printed_usa",
)


def get_inventory_multiplier(product):
    try:
        multiplier = int(product.get("inventory_multiplier") or 1)
        return multiplier if multiplier > 0 else 1
    except (TypeError, ValueError):
        return 1


def fetch_product_inventory_row(product_id):
    return fetch_one(
        """
        SELECT
            i.inventory_item_id,
            COALESCE(i.Importtoys, 0) AS Importtoys,
            COALESCE(pi.reserved_usa, 0) AS reserved_usa,
            COALESCE(pi.GlobalUSA, 0) AS GlobalUSA,
            COALESCE(pi.Amazon, 0) AS Amazon,
            COALESCE(pi.Zapfilment, 0) AS Zapfilment,
            COALESCE(pi.outbound, 0) AS outbound,
            COALESCE(pi.printed_usa, 0) AS printed_usa
        FROM ProductInfo p
        JOIN Inventory i ON i.inventory_item_id = p.inventory_item_id
        LEFT JOIN ProductInventory pi ON pi.idProductInfo = p.idProductInfo
        WHERE p.idProductInfo = %s
        """,
        (product_id,),
    )


def lock_product_inventory_tx(cursor, product_id):
    cursor.execute(
        "INSERT IGNORE INTO ProductInventory (idProductInfo) VALUES (%s)",
        (product_id,),
    )
    cursor.execute(
        """
        SELECT idProductInfo, reserved_usa, GlobalUSA, Amazon, Zapfilment, outbound, printed_usa
        FROM ProductInventory
        WHERE idProductInfo = %s
        FOR UPDATE
        """,
        (product_id,),
    )
    return cursor.fetchone()


def product_inventory_snapshot(row):
    return {
        field: int((row or {}).get(field) or 0)
        for field in PRODUCT_INVENTORY_FIELDS
    }


def log_product_inventory_form_update(inventory_item_id, product_id, old_data, new_data):
    old_shared = {"Importtoys": int((old_data or {}).get("Importtoys") or 0)}
    new_shared = {"Importtoys": int((new_data or {}).get("Importtoys") or 0)}
    if old_shared != new_shared:
        log_audit(
            table="Inventory",
            action="UPDATE",
            inventory_item_id=inventory_item_id,
            old_data=old_shared,
            new_data=new_shared,
        )

    old_product = product_inventory_snapshot(old_data)
    new_product = product_inventory_snapshot(new_data)
    if old_product != new_product:
        log_audit(
            table="ProductInventory",
            action="PRODUCT_INVENTORY_UPDATE",
            product_id=product_id,
            old_data=old_product,
            new_data=new_product,
        )


def inventory_units_to_sets(inventory_row, multiplier):
    if not inventory_row:
        return None

    display_row = dict(inventory_row)

    value = display_row.get("Importtoys")
    if value is not None:
        display_row["Importtoys"] = int(value or 0) // multiplier

    return display_row


def inventory_sets_to_units(inventory_data, multiplier):
    inventory_fields = ("Importtoys", *PRODUCT_INVENTORY_FIELDS)

    converted = {}

    for field in inventory_fields:
        value = inventory_data.get(field)

        if value in ("", None):
            converted[field] = None
        else:
            quantity = int(value)
            converted[field] = quantity * multiplier if field == "Importtoys" else quantity

    return converted


def update_all_inventories(inventory_item_id, inventory_data, product_id=None):
    logging.debug(f"Starting inventory update for item_id={inventory_item_id} with data={inventory_data}")

    valid_columns = ("Importtoys", *PRODUCT_INVENTORY_FIELDS)

    # 1) Build dict of clean data, excluding fields not being updated
    cleaned_data = {}
    for loc_name, quantity in inventory_data.items():
        if loc_name not in valid_columns:
            logging.warning(f"Ignoring invalid location: {loc_name}")
            continue

        # Only include fields that have a valid integer value
        if quantity is not None and str(quantity).strip() != '':
            try:
                cleaned_data[loc_name] = int(quantity)
            except ValueError:
                logging.error(f"Invalid quantity '{quantity}' for {loc_name}")
                return False, f"Invalid quantity '{quantity}' for {loc_name}"
        else:
            # Skip fields that are not being updated
            logging.debug(f"Skipping update for {loc_name} as no new value was provided.")
            continue

    if not cleaned_data:
        logging.error("No valid inventory data provided for update.")
        return False, "No valid inventory data provided for update."

    shared_data = {
        key: value for key, value in cleaned_data.items()
        if key == "Importtoys"
    }
    product_data = {
        key: value for key, value in cleaned_data.items()
        if key in PRODUCT_INVENTORY_FIELDS
    }
    if product_data and not product_id:
        return False, "A product is required when updating product-specific inventory."

    conn = get_db()
    if conn is None:
        return False, "Database unavailable."

    cursor = None
    try:
        conn.autocommit = False
        cursor = conn.cursor(dictionary=True)

        if shared_data:
            set_clause = ", ".join(f"{column} = %s" for column in shared_data)
            cursor.execute(
                f"UPDATE Inventory SET {set_clause} WHERE inventory_item_id = %s",
                tuple(shared_data.values()) + (inventory_item_id,),
            )

        if product_data:
            lock_product_inventory_tx(cursor, product_id)
            set_clause = ", ".join(f"{column} = %s" for column in product_data)
            cursor.execute(
                f"UPDATE ProductInventory SET {set_clause} WHERE idProductInfo = %s",
                tuple(product_data.values()) + (product_id,),
            )

        conn.commit()
        logging.info("Inventory updated successfully in local DB.")
        return True, "Inventory updated successfully in local DB."
    except Exception:
        conn.rollback()
        logging.exception("Local inventory update failed")
        return False, "Local DB update failed."
    finally:
        try:
            conn.autocommit = True
            if cursor:
                cursor.close()
        except Exception:
            pass


def update_importtoys_inventory(product_id, quantity_change):
    """
    Updates the Importtoys inventory by adding the specified quantity for the given product,
    and also audits the changes in Inventory_Audit.

    :param product_id: The idProductInfo of the product.
    :param quantity_change: The quantity to add (can be negative for deductions).
    :return: Tuple (success: bool, message: str)
    """
    try:
        # 1. Retrieve inventory_item_id from ProductInfo
        inventory_item_query = """
            SELECT inventory_item_id
            FROM ProductInfo
            WHERE idProductInfo = %s
        """
        inventory_item = fetch_one(inventory_item_query, params=(product_id,))
        if not inventory_item:
            logging.error(f"No Inventory Item found for product_id {product_id}.")
            return False, "Inventory Item not found for this product."

        inventory_item_id = inventory_item.get('inventory_item_id')
        if not inventory_item_id:
            logging.error(f"inventory_item_id is missing for product_id {product_id}.")
            return False, "Inventory Item ID is missing in ProductInfo."

        # 2. Fetch the old Inventory row (before update)
        old_row_query = """
            SELECT *
            FROM Inventory
            WHERE inventory_item_id = %s
        """
        old_row = fetch_one(old_row_query, params=(inventory_item_id,))
        if not old_row:
            logging.error(f"No matching Inventory row found for inventory_item_id {inventory_item_id}.")
            return False, "No matching Inventory row found to update."

        # 3. Perform the update (Importtoys = Importtoys + quantity_change)
        update_query = """
            UPDATE Inventory
            SET Importtoys = Importtoys + %s
            WHERE inventory_item_id = %s
        """
        success = execute_query(update_query, params=(quantity_change, inventory_item_id))
        if not success:
            return False, "Failed to update Importtoys inventory."

        # 4. Fetch the new/updated row
        new_row = fetch_one(old_row_query, params=(inventory_item_id,))
        if not new_row:
            # This would be unusual — we just updated it, so it should still exist
            logging.error(f"Unable to fetch new row for inventory_item_id {inventory_item_id} after update.")
            return False, "Failed to fetch updated Inventory record."

        # 5. Log the audit record
        #    We pass 'UPDATE' along with old_data, new_data
        log_audit(
            table='Inventory',
            action='UPDATE',
            inventory_item_id=inventory_item_id,
            old_data=old_row,
            new_data=new_row
        )

        message = f"Importtoys inventory updated successfully. New Importtoys={new_row['Importtoys']}."
        logging.info(message)
        return True, message

    except Exception as e:
        current_app.logger.exception(f"Exception occurred while updating Importtoys inventory: {e}")
        return False, "An error occurred while updating inventory."
