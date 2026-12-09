"""Add the product deletion flag and the active product view."""
from fba_restock_worker import load_environment


def migrate(connection):
    with connection.cursor() as cursor:
        cursor.execute("SET SESSION lock_wait_timeout = 3")
        cursor.execute(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name='ProductInfo' AND column_name='deleted_at'"
        )
        if not cursor.fetchone()[0]:
            cursor.execute("ALTER TABLE ProductInfo ADD COLUMN deleted_at DATETIME(6) NULL DEFAULT NULL, ALGORITHM=INSTANT")
        cursor.execute("CREATE OR REPLACE SQL SECURITY INVOKER VIEW active_products AS "
                       "SELECT * FROM ProductInfo WHERE deleted_at IS NULL")
    connection.commit()


if __name__ == '__main__':
    import mysql.connector
    load_environment()
    from config import Config
    config = Config.CLONE_DB if Config.USE_CLONE else Config.NEW_DB
    with mysql.connector.connect(**config) as connection:
        migrate(connection)
    print('Product soft deletion schema is ready.')
