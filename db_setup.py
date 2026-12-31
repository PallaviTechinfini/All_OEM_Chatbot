"""
db_setup.py — Idempotent MySQL database and schema setup for all_oem_chat.

Checks whether the target database and each of its 6 tables already exist:
  - Existing database / tables are left untouched (no changes).
  - Missing database / tables are created automatically.

Run directly from CLI:
    python db_setup.py
    python db_setup.py --database all_oem_chat
"""

import argparse
import logging
import re
import mysql.connector
from config import Config

logger = logging.getLogger(__name__)

# Ordered list so `sessions` is created before `messages` (foreign key).
TABLES: list[tuple[str, str]] = [
    (
        "sessions",
        """
        CREATE TABLE IF NOT EXISTS sessions (
            id VARCHAR(255) PRIMARY KEY,
            shop VARCHAR(64) NULL,
            first_message_at DATETIME,
            last_message_at DATETIME,
            message_count INT DEFAULT 0,
            first_intent VARCHAR(100),
            tokens_total INT DEFAULT 0,
            duration_seconds INT DEFAULT 0,
            INDEX idx_sessions_shop (shop)
        )
        """,
    ),
    (
        "messages",
        """
        CREATE TABLE IF NOT EXISTS messages (
            id INT AUTO_INCREMENT PRIMARY KEY,
            session_id VARCHAR(255),
            created_at DATETIME,
            user_message TEXT,
            ai_message TEXT,
            intent VARCHAR(100),
            stage VARCHAR(100),
            entities JSON,
            suggestions JSON,
            products JSON,
            tokens_input INT DEFAULT 0,
            tokens_output INT DEFAULT 0,
            FOREIGN KEY (session_id) REFERENCES sessions(id)
        )
        """,
    ),
    (
        "products_shown",
        """
        CREATE TABLE IF NOT EXISTS products_shown (
            id INT AUTO_INCREMENT PRIMARY KEY,
            session_id VARCHAR(255),
            message_id INT,
            created_at DATETIME,
            source VARCHAR(50),
            product_id VARCHAR(255),
            title TEXT,
            sku VARCHAR(255),
            price VARCHAR(50),
            vendor VARCHAR(255),
            availability JSON
        )
        """,
    ),
    (
        "ai_calls",
        """
        CREATE TABLE IF NOT EXISTS ai_calls (
            id INT AUTO_INCREMENT PRIMARY KEY,
            session_id VARCHAR(255),
            message_id INT,
            created_at DATETIME,
            call_type VARCHAR(100),
            source VARCHAR(64) NULL,
            site VARCHAR(128) NULL,
            model VARCHAR(100),
            prompt TEXT,
            response TEXT,
            tokens_input INT,
            tokens_output INT,
            tokens_total INT,
            INDEX idx_ai_calls_source (source),
            INDEX idx_ai_calls_site (site)
        )
        """,
    ),
    (
        "product_events",
        """
        CREATE TABLE IF NOT EXISTS product_events (
            id INT AUTO_INCREMENT PRIMARY KEY,
            session_id VARCHAR(255),
            shop VARCHAR(64) NULL,
            message_id INT,
            product_id VARCHAR(255),
            event_type VARCHAR(50),
            created_at DATETIME,
            INDEX idx_product_events_shop (shop)
        )
        """,
    ),
    (
        "chat_ratings",
        """
        CREATE TABLE IF NOT EXISTS chat_ratings (
            id INT AUTO_INCREMENT PRIMARY KEY,
            session_id VARCHAR(255) NOT NULL,
            message_id INT NULL,
            rating TINYINT NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            UNIQUE KEY uq_chat_ratings_session (session_id),
            INDEX idx_chat_ratings_created (created_at)
        )
        """,
    ),
]


def _validate_db_name(db_name: str) -> str:
    clean = (db_name or "").strip()
    if not clean or not re.fullmatch(r"[A-Za-z0-9_]+", clean):
        raise ValueError(f"Invalid MySQL database name: {db_name!r}")
    return clean


def ensure_database(
    host: str, user: str, password: str, database: str
) -> bool:
    """Check if `database` exists; create it only if missing.

    Returns True if created, False if it already existed (or creation was skipped).
    """
    db_name = _validate_db_name(database)
    conn = mysql.connector.connect(host=host, user=user, password=password)
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA WHERE SCHEMA_NAME = %s",
            (db_name,),
        )
        if cursor.fetchone():
            logger.debug("Database '%s' already exists — no changes made.", db_name)
            return False
        cursor.execute(
            f"CREATE DATABASE `{db_name}` "
            "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        )
        conn.commit()
        logger.info("Created database '%s'.", db_name)
        return True
    finally:
        cursor.close()
        conn.close()


def _ensure_shop_columns(cursor) -> None:
    """Idempotently add `shop` column + index to existing sessions/product_events."""
    for table, after_col, idx_name in (
        ("sessions", "id", "idx_sessions_shop"),
        ("product_events", "session_id", "idx_product_events_shop"),
    ):
        cursor.execute(
            """
            SELECT COLUMN_NAME
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = 'shop'
            """,
            (table,),
        )
        if not cursor.fetchone():
            cursor.execute(
                f"ALTER TABLE `{table}` ADD COLUMN `shop` VARCHAR(64) NULL AFTER `{after_col}`"
            )
            logger.info("Migration: added column '%s.shop'.", table)

        cursor.execute(
            """
            SELECT INDEX_NAME
            FROM INFORMATION_SCHEMA.STATISTICS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s
            """,
            (table, idx_name),
        )
        if not cursor.fetchone():
            cursor.execute(f"ALTER TABLE `{table}` ADD INDEX `{idx_name}` (`shop`)")
            logger.info("Migration: added index '%s' on '%s'.", idx_name, table)


def _ensure_ai_calls_columns(cursor) -> None:
    """Idempotently add `source` and `site` columns + indexes to existing ai_calls."""
    for col, ddl, after_col, idx_name in (
        ("source", "VARCHAR(64) NULL", "call_type", "idx_ai_calls_source"),
        ("site", "VARCHAR(128) NULL", "source", "idx_ai_calls_site"),
    ):
        cursor.execute(
            """
            SELECT COLUMN_NAME
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'ai_calls' AND COLUMN_NAME = %s
            """,
            (col,),
        )
        if not cursor.fetchone():
            cursor.execute(
                f"ALTER TABLE `ai_calls` ADD COLUMN `{col}` {ddl} AFTER `{after_col}`"
            )
            logger.info("Migration: added column 'ai_calls.%s'.", col)

        cursor.execute(
            """
            SELECT INDEX_NAME
            FROM INFORMATION_SCHEMA.STATISTICS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'ai_calls' AND INDEX_NAME = %s
            """,
            (idx_name,),
        )
        if not cursor.fetchone():
            cursor.execute(f"ALTER TABLE `ai_calls` ADD INDEX `{idx_name}` (`{col}`)")
            logger.info("Migration: added index '%s' on 'ai_calls'.", idx_name)


def _ensure_analytics_indexes(cursor) -> None:
    """Idempotently add indexes on existing tables used by analytics queries."""
    cursor.execute(
        """
        SELECT TABLE_NAME, INDEX_NAME
        FROM INFORMATION_SCHEMA.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME IN ('sessions', 'ai_calls', 'product_events')
        """
    )
    existing: set[tuple[str, str]] = set()
    for row in cursor.fetchall() or []:
        tname = row["TABLE_NAME"] if isinstance(row, dict) else row[0]
        iname = row["INDEX_NAME"] if isinstance(row, dict) else row[1]
        existing.add((str(tname).lower(), str(iname).lower()))

    specs = (
        ("sessions", "idx_sessions_first_msg", "(`first_message_at`)"),
        ("sessions", "idx_sessions_shop_first", "(`shop`, `first_message_at`)"),
        ("ai_calls", "idx_ai_calls_type_created", "(`call_type`, `created_at`)"),
        ("ai_calls", "idx_ai_calls_session", "(`session_id`)"),
        ("product_events", "idx_pe_type_created", "(`event_type`, `created_at`)"),
        ("product_events", "idx_pe_created", "(`created_at`)"),
        ("product_events", "idx_pe_session", "(`session_id`)"),
    )
    for table, idx_name, cols_sql in specs:
        if (table.lower(), idx_name.lower()) in existing:
            continue
        try:
            cursor.execute(f"ALTER TABLE `{table}` ADD INDEX `{idx_name}` {cols_sql}")
            logger.info("Migration: added index '%s' on '%s'.", idx_name, table)
        except mysql.connector.Error as exc:
            logger.warning("Index '%s' on '%s' skipped (%s).", idx_name, table, exc)


def ensure_tables(cursor) -> tuple[list[str], list[str]]:
    """Check each required table; create only those that do not exist.

    Returns (created_tables, existing_tables).
    """
    cursor.execute(
        """
        SELECT TABLE_NAME
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_SCHEMA = DATABASE()
        """
    )
    existing = set()
    for row in cursor.fetchall():
        name = row["TABLE_NAME"] if isinstance(row, dict) else row[0]
        existing.add(str(name).lower())

    created_tables: list[str] = []
    existing_tables: list[str] = []

    for table_name, ddl in TABLES:
        if table_name.lower() in existing:
            logger.debug("Table '%s' already exists — no changes made.", table_name)
            existing_tables.append(table_name)
        else:
            cursor.execute(ddl)
            logger.info("Created table '%s'.", table_name)
            created_tables.append(table_name)

    _ensure_shop_columns(cursor)
    _ensure_ai_calls_columns(cursor)
    _ensure_analytics_indexes(cursor)
    return created_tables, existing_tables


def setup_database(
    *,
    host: str | None = None,
    user: str | None = None,
    password: str | None = None,
    database: str | None = None,
) -> dict:
    """Idempotently ensure the target MySQL database and its 6 tables exist."""
    db_host = host or Config.HOST
    db_user = user or Config.DATABASE_USER
    db_pass = Config.DATABASE_PASSWORD if password is None else password
    db_name = _validate_db_name(database or Config.DATABASE or "all_oem_chat")

    db_created = False
    try:
        db_created = ensure_database(db_host, db_user, db_pass, db_name)
    except mysql.connector.Error as exc:
        # On managed/live hosts the app user may lack CREATE DATABASE privilege
        # when the database was already provisioned by an admin.
        logger.warning(
            "Database check/create skipped (%s); connecting directly to '%s'.",
            exc,
            db_name,
        )

    conn = mysql.connector.connect(
        host=db_host, user=db_user, password=db_pass, database=db_name
    )
    cursor = conn.cursor(dictionary=True, buffered=True)
    try:
        created_tables, existing_tables = ensure_tables(cursor)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()

    return {
        "database": db_name,
        "db_created": db_created,
        "created_tables": created_tables,
        "existing_tables": existing_tables,
    }


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s | %(name)s | %(message)s",
    )
    parser = argparse.ArgumentParser(
        description="Idempotently initialize the MySQL database and 6 required tables."
    )
    parser.add_argument(
        "--database",
        default=None,
        help="Target database name (defaults to Config.DATABASE from .env).",
    )
    args = parser.parse_args()
    summary = setup_database(database=args.database)
    print(
        f"DB setup complete for '{summary['database']}': "
        f"db_created={summary['db_created']}, "
        f"created_tables={summary['created_tables']}, "
        f"existing_tables={summary['existing_tables']}"
    )
