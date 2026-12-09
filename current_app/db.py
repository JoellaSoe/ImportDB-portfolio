import mysql.connector
from mysql.connector import Error
from flask import current_app, g
import logging
import os
from decimal import Decimal
from datetime import date, datetime
from dotenv import load_dotenv
load_dotenv()

def get_db():
    """
    Returns a DB connection based on USE_CLONE toggle.
    """
    use_clone = current_app.config.get("USE_CLONE", False)
    key = "clone_db_conn" if use_clone else "live_db_conn"
    cfg = current_app.config["CLONE_DB"] if use_clone else current_app.config["NEW_DB"]

    conn = getattr(g, key, None)
    if conn is None:
        try:
            conn = mysql.connector.connect(**cfg)
            conn.autocommit = True
            setattr(g, key, conn)
        except Error as e:
            logging.error(f"Error connecting to database: {e}")
            setattr(g, key, None)
            return None

    return conn

def fetch_all(query, params=None):
    """
    Fetch all results from a SELECT query.
    """
    conn = get_db()
    if conn is None:
        logging.error("Cannot fetch data, database connection not established.")
        return []

    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(query, params)
        results = cursor.fetchall()
        cursor.close()
        return results
    except Error as e:
        logging.error(f"Error fetching data: {e}")
        return []


def fetch_one(query, params=None):
    """
    Fetch a single record from a SELECT query.
    """
    results = fetch_all(query, params)
    return results[0] if results else None


def execute_query(query, params=None):
    """
    Execute an INSERT, UPDATE, or DELETE query.
    """
    conn = get_db()
    if conn is None:
        logging.error("Cannot execute query, database connection not established.")
        return False

    try:
        cursor = conn.cursor()
        cursor.execute(query, params)
        conn.commit()
        cursor.close()
        logging.debug("Executed query: %s", query)
        return True
    except Error as e:
        logging.error(f"Error executing query: {e}")
        return False


def execute_insert(query, params=None):
    """
    Execute INSERT and return inserted ID.
    """
    conn = get_db()
    if conn is None:
        logging.error("Cannot execute insert, database connection not established.")
        return None

    try:
        cursor = conn.cursor()
        cursor.execute(query, params)
        conn.commit()
        inserted_id = cursor.lastrowid
        cursor.close()
        logging.debug("Inserted row with ID: %s", inserted_id)
        return inserted_id
    except Error as e:
        logging.error(f"Error executing insert: {e}")
        return None

def close_db(e=None):
    """
    Close the DB connections at the end of the request.
    """
    for key in ["live_db_conn", "clone_db_conn"]:
        conn = getattr(g, key, None)
        if conn is not None and conn.is_connected():
            conn.close()
            setattr(g, key, None)
