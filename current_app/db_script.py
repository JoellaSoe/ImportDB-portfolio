# db_script.py

import mysql.connector
from mysql.connector import Error
import logging

# Configure logging for standalone scripts
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

class Database:
    def __init__(self, db_config):
        """
        Initialize the Database instance with configuration.

        Args:
            db_config (dict): Database configuration dictionary.
        """
        self.db_config = db_config
        self.connection = None

    def connect(self):
        """
        Establish a database connection.
        """
        if self.connection is None or not self.connection.is_connected():
            try:
                self.connection = mysql.connector.connect(**self.db_config)
                logging.info("Connected to the database.")
            except Error as e:
                logging.error(f"Error connecting to the database: {e}")
                self.connection = None

    def fetch_all(self, query, params=None):
        """
        Fetch all results from a SELECT query.

        Args:
            query (str): SQL SELECT query.
            params (tuple, optional): Parameters for parameterized query.

        Returns:
            list of dict: Fetched records as dictionaries.
        """
        self.connect()
        if self.connection is None:
            logging.error("Database connection not established.")
            return []

        try:
            cursor = self.connection.cursor(dictionary=True)
            cursor.execute(query, params)
            results = cursor.fetchall()
            cursor.close()
            logging.info(f"Fetched {len(results)} records.")
            return results
        except Error as e:
            logging.error(f"Error fetching data: {e}")
            return []

    def fetch_one(self, query, params=None):
        """
        Fetch a single record from a SELECT query.

        Args:
            query (str): SQL SELECT query.
            params (tuple, optional): Parameters for parameterized query.

        Returns:
            dict or None: Fetched record as a dictionary or None if not found.
        """
        results = self.fetch_all(query, params)
        return results[0] if results else None

    def execute_query(self, query, params=None):
        """
        Execute an INSERT, UPDATE, or DELETE query.

        Args:
            query (str): SQL query to execute.
            params (tuple, optional): Parameters for parameterized query.

        Returns:
            bool: True if successful, False otherwise.
        """
        self.connect()
        if self.connection is None:
            logging.debug("Database connection not established.")
            return False

        try:
            logging.debug("Executing query: %s", query)
            cursor = self.connection.cursor()
            cursor.execute(query, params)
            self.connection.commit()
            cursor.close()
            logging.info("Executed query successfully.")
            return True
        except Error as e:
            logging.error(f"Error executing query: {e}")
            return False

    def execute_insert(self, query, params=None):
        """
        Execute an INSERT query and return the inserted ID.

        Args:
            query (str): SQL INSERT query.
            params (tuple, optional): Parameters for parameterized query.

        Returns:
            int or None: Inserted row ID or None if failed.
        """
        self.connect()
        if self.connection is None:
            logging.error("Database connection not established.")
            return None

        try:
            cursor = self.connection.cursor()
            cursor.execute(query, params)
            self.connection.commit()
            inserted_id = cursor.lastrowid
            cursor.close()
            logging.info(f"Inserted row with ID: {inserted_id}")
            return inserted_id
        except Error as e:
            logging.error(f"Error executing insert: {e}")
            return None

    def close(self):
        """
        Close the database connection.
        """
        if self.connection is not None and self.connection.is_connected():
            self.connection.close()
            logging.info("Database connection closed.")
