# shopify_update_api.py

import requests
import json
import logging  # Ensure logging is configured appropriately

def update_inventory(inventory_item_id, location_id, new_quantity, creds_file='config/shop_creds.json'):
    """
    Updates the inventory level of a Shopify product.

    Args:
        inventory_item_id (str): The inventory item ID of the product.
        location_id (str): The location ID where inventory is stored.
        new_quantity (int): The new inventory quantity to set.

    Returns:
        tuple:
            bool: True if the update was successful, False otherwise.
            str: The response message (success or error).
    """
    # Validate `new_quantity`
    if new_quantity is None:
        return False, "New quantity cannot be None."

    try:
        new_quantity = int(new_quantity)
    except (ValueError, TypeError):
        return False, "Invalid quantity type. Must be an integer."

    if new_quantity < 0:
        return False, "Quantity cannot be negative."

    # Load Shopify credentials from the JSON file
    try:
        with open(creds_file, 'r') as file:
            creds = json.load(file)

        # Ensure the access token and shop name exist
        if 'api_token' not in creds or 'shop_name' not in creds:
            return False, "Missing 'api_token' or 'shop_name' in credentials file."

        SHOP_NAME = creds['shop_name']
        ACCESS_TOKEN = creds['api_token']
    except Exception as e:
        logging.error(f"Error loading credentials: {e}")
        return False, f"Error loading credentials: {e}"

    # API headers for authentication
    headers = {
        'Content-Type': 'application/json',
        'X-Shopify-Access-Token': ACCESS_TOKEN
    }

    # URL for updating inventory levels
    url = f'https://{SHOP_NAME}/admin/api/2025-01/inventory_levels/set.json'

    # Data payload to update the inventory level
    data = {
        'location_id': location_id,
        'inventory_item_id': inventory_item_id,
        'available': new_quantity
    }

    logging.debug(f"Updating Shopify Inventory with data: {data}")

    # Make the request to update inventory
    try:
        response = requests.post(url, json=data, headers=headers)
        logging.debug(f"Shopify API Response: {response.status_code} - {response.text}")

        if response.status_code == 200:
            return True, "Inventory updated successfully on Shopify!"
        else:
            # Extract error message from Shopify response if available
            try:
                error_message = response.json().get('errors', response.text)
            except json.JSONDecodeError:
                error_message = response.text
            return False, f"Error updating Shopify inventory: {response.status_code} - {error_message}"
    except requests.exceptions.RequestException as e:
        logging.error(f"Error making request to Shopify API: {e}")
        return False, f"Error making request to Shopify API: {e}"
