# import json
# import logging
# import mysql.connector
# from contextlib import contextmanager
# from datetime import datetime, timezone, timedelta
# from config import Config

# logger = logging.getLogger(__name__)

# # 🔥 UPDATE THESE
# DB_CONFIG = {
#     "host": Config.HOST,
#     "user": Config.DATABASE_USER,
#     "password": Config.DATABASE_PASSWORD,
#     "database": Config.DATABASE,
# }


# def _table_column_names(cursor, table: str) -> set:
#     cursor.execute(
#         """SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
#            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s""",
#         (table,),
#     )
#     return {r["COLUMN_NAME"] for r in cursor.fetchall()}


# def _ensure_content_generation_schema(cursor):
#     """ALTER existing installs when new content-generation columns were added."""
#     cursor.execute(
#         """SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES
#            WHERE TABLE_SCHEMA = DATABASE()
#              AND TABLE_NAME IN ('generated_content', 'product_history')"""
#     )
#     have = {r["TABLE_NAME"] for r in cursor.fetchall()}
#     if "generated_content" in have:
#         cols = _table_column_names(cursor, "generated_content")
#         for col, ddl in (
#             ("appliance_type", "VARCHAR(100)"),
#             ("batch_id", "VARCHAR(36)"),
#             ("product_image_url", "VARCHAR(1024)"),
#         ):
#             if col not in cols:
#                 cursor.execute(
#                     f"ALTER TABLE generated_content ADD COLUMN `{col}` {ddl}"
#                 )
#                 logger.info("migration: added generated_content.%s", col)
#     if "product_history" in have:
#         cols = _table_column_names(cursor, "product_history")
#         for col, ddl in (
#             ("batch_id", "VARCHAR(36)"),
#             ("product_image_url", "VARCHAR(1024)"),
#             ("shopify_url", "VARCHAR(1024)"),
#         ):
#             if col not in cols:
#                 cursor.execute(f"ALTER TABLE product_history ADD COLUMN `{col}` {ddl}")
#                 logger.info("migration: added product_history.%s", col)


# def init_db():
#     with get_db() as (conn, cursor):

#         cursor.execute(
#             """
#         CREATE TABLE IF NOT EXISTS sessions (
#             id VARCHAR(255) PRIMARY KEY,
#             first_message_at DATETIME,
#             last_message_at DATETIME,
#             message_count INT DEFAULT 0,
#             first_intent VARCHAR(100),
#             tokens_total INT DEFAULT 0,
#             duration_seconds INT DEFAULT 0
#         )
#         """
#         )

#         cursor.execute(
#             """
#         CREATE TABLE IF NOT EXISTS messages (
#             id INT AUTO_INCREMENT PRIMARY KEY,
#             session_id VARCHAR(255),
#             created_at DATETIME,
#             user_message TEXT,
#             ai_message TEXT,
#             intent VARCHAR(100),
#             stage VARCHAR(100),
#             entities JSON,
#             suggestions JSON,
#             products JSON,
#             tokens_input INT DEFAULT 0,
#             tokens_output INT DEFAULT 0,
#             FOREIGN KEY (session_id) REFERENCES sessions(id)
#         )
#         """
#         )

#         cursor.execute(
#             """
#         CREATE TABLE IF NOT EXISTS products_shown (
#             id INT AUTO_INCREMENT PRIMARY KEY,
#             session_id VARCHAR(255),
#             message_id INT,
#             created_at DATETIME,
#             source VARCHAR(50),
#             product_id VARCHAR(255),
#             title TEXT,
#             sku VARCHAR(255),
#             price VARCHAR(50),
#             vendor VARCHAR(255),
#             availability JSON
#         )
#         """
#         )

#         cursor.execute(
#             """
#         CREATE TABLE IF NOT EXISTS ai_calls (
#             id INT AUTO_INCREMENT PRIMARY KEY,
#             session_id VARCHAR(255),
#             message_id INT,
#             created_at DATETIME,
#             call_type VARCHAR(100),
#             model VARCHAR(100),
#             prompt TEXT,
#             response TEXT,
#             tokens_input INT,
#             tokens_output INT,
#             tokens_total INT
#         )
#         """
#         )

#         cursor.execute(
#             """
#         CREATE TABLE IF NOT EXISTS product_events (
#             id INT AUTO_INCREMENT PRIMARY KEY,
#             session_id VARCHAR(255),
#             message_id INT,
#             product_id VARCHAR(255),
#             event_type VARCHAR(50),
#             created_at DATETIME
#         )
#         """
#         )
#         cursor.execute(
#             """
#         CREATE TABLE IF NOT EXISTS chat_ratings (
#             id INT AUTO_INCREMENT PRIMARY KEY,
#             session_id VARCHAR(255) NOT NULL,
#             message_id INT NULL,
#             rating TINYINT NOT NULL,
#             created_at DATETIME NOT NULL,
#             updated_at DATETIME NOT NULL,
#             UNIQUE KEY uq_chat_ratings_session (session_id),
#             INDEX idx_chat_ratings_created (created_at)
#         )
#         """
#         )

#     logger.info("MySQL tables initialized successfully ✅")


# # ---------------------------------------------------------------------------
# # Connection helper
# # ---------------------------------------------------------------------------
# @contextmanager
# def get_db():
#     conn = mysql.connector.connect(**DB_CONFIG)
#     cursor = conn.cursor(dictionary=True)
#     try:
#         yield conn, cursor
#         conn.commit()
#     except Exception:
#         conn.rollback()
#         raise
#     finally:
#         cursor.close()
#         conn.close()


# # ---------------------------------------------------------------------------
# # Helpers
# # ---------------------------------------------------------------------------
# def _now():
#     return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# def _dt_str(v):
#     """DATETIME -> 'YYYY-MM-DD HH:MM:SS'.
#     Flask's jsonify turns a raw datetime into an RFC-822 string
#     ('Tue, 20 Oct 2026 10:00:00 GMT') which analytics.html could not parse,
#     so every date showed 'Invalid Date'."""
#     if v is None:
#         return None
#     if isinstance(v, datetime):
#         return v.strftime("%Y-%m-%d %H:%M:%S")
#     return str(v)


# def _product_url(p):
#     """Store page for a saved product card (same URL rule as partfinder.html)."""
#     handle = (p.get("handle") or "").strip()
#     if handle:
#         return f"https://genuinereplacementparts.com/products/{handle}"
#     u = (p.get("search_url") or "").strip()
#     return u if u.lower().startswith(("http://", "https://")) else None


# def _build_product_lookup(msg_rows):
#     """Map product_id / sku / handle -> display details, from messages.products JSON.
#     msg_rows are newest-first, so the first hit for a key is the latest version."""
#     lookup = {}
#     for r in msg_rows:
#         try:
#             items = json.loads(r["products"] or "[]")
#         except Exception:
#             continue
#         for p in items:
#             if not isinstance(p, dict):
#                 continue
#             details = {
#                 "title": p.get("title"),
#                 "sku": p.get("sku"),
#                 "vendor": p.get("vendor"),
#                 "price": p.get("price"),
#                 "image": p.get("image"),
#                 "handle": p.get("handle"),
#                 "product_type": p.get("product_type"),
#                 "short_reason": p.get("short_reason"),
#                 "url": _product_url(p),
#             }
#             for key in (p.get("product_id"), p.get("sku"), p.get("handle")):
#                 if key:
#                     lookup.setdefault(str(key).strip().lower(), details)
#     return lookup


# def _product_details(lookup, pid):
#     return lookup.get(str(pid or "").strip().lower())


# def ensure_session(session_id: str):
#     with get_db() as (conn, cursor):
#         cursor.execute(
#             """INSERT IGNORE INTO sessions (id, first_message_at, last_message_at)
#                VALUES (%s, %s, %s)""",
#             (session_id, _now(), _now()),
#         )


# # ---------------------------------------------------------------------------
# # Save Message
# # ---------------------------------------------------------------------------
# def save_message(
#     *,
#     session_id,
#     user_message,
#     ai_message,
#     intent,
#     stage,
#     entities,
#     suggestions=None,
#     products=None,
#     tokens_input=0,
#     tokens_output=0,
# ):
#     ensure_session(session_id)
#     now = _now()

#     with get_db() as (conn, cursor):
#         cursor.execute(
#             """INSERT INTO messages
#                (session_id, created_at, user_message, ai_message,
#                 intent, stage, entities, suggestions, products,
#                 tokens_input, tokens_output)
#                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
#             (
#                 session_id,
#                 now,
#                 user_message,
#                 ai_message,
#                 intent,
#                 stage,
#                 json.dumps(entities),
#                 json.dumps(suggestions or []),
#                 json.dumps(products or []),
#                 tokens_input,
#                 tokens_output,
#             ),
#         )

#         message_id = cursor.lastrowid

#         cursor.execute(
#             """UPDATE sessions SET
#                last_message_at = %s,
#                message_count = message_count + 1,
#                tokens_total = tokens_total + %s,
#                duration_seconds = TIMESTAMPDIFF(SECOND, first_message_at, %s),
#                first_intent = COALESCE(first_intent, %s)
#                WHERE id = %s""",
#             (now, tokens_input + tokens_output, now, intent, session_id),
#         )

#     return message_id


# # ---------------------------------------------------------------------------
# # Save Products
# # ---------------------------------------------------------------------------
# def save_products(session_id, message_id, algolia_products, ai_suggestions):
#     now = _now()
#     rows = []

#     for p in algolia_products:
#         rows.append(
#             (
#                 session_id,
#                 message_id,
#                 now,
#                 "algolia",
#                 p.get("objectID") or p.get("id"),
#                 p.get("title"),
#                 p.get("sku"),
#                 str(p.get("price", "")),
#                 p.get("vendor"),
#                 json.dumps(p.get("availability") or {}),
#             )
#         )

#     for s in ai_suggestions:
#         full = s.get("full_product") or {}
#         rows.append(
#             (
#                 session_id,
#                 message_id,
#                 now,
#                 s.get("source", "ai_suggestion"),
#                 s.get("part_number") or full.get("objectID"),
#                 s.get("name") or full.get("title"),
#                 s.get("part_number") or full.get("sku"),
#                 str(full.get("price", "")),
#                 s.get("vendor") or full.get("vendor"),
#                 json.dumps(full.get("availability") or {}),
#             )
#         )

#     if not rows:
#         return

#     with get_db() as (conn, cursor):
#         cursor.executemany(
#             """INSERT INTO products_shown
#                (session_id, message_id, created_at, source,
#                 product_id, title, sku, price, vendor, availability)
#                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
#             rows,
#         )


# # ---------------------------------------------------------------------------
# # Save AI Call
# # ---------------------------------------------------------------------------
# def save_ai_call(
#     *,
#     session_id,
#     message_id,
#     call_type,
#     model,
#     prompt,
#     response,
#     tokens_input=0,
#     tokens_output=0,
# ):
#     tokens_total = tokens_input + tokens_output

#     with get_db() as (conn, cursor):
#         cursor.execute(
#             """INSERT INTO ai_calls
#                (session_id, message_id, created_at, call_type, model,
#                 prompt, response, tokens_input, tokens_output, tokens_total)
#                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
#             (
#                 session_id,
#                 message_id,
#                 _now(),
#                 call_type,
#                 model,
#                 prompt,
#                 response,
#                 tokens_input,
#                 tokens_output,
#                 tokens_total,
#             ),
#         )

#         cursor.execute(
#             """SELECT COALESCE(SUM(tokens_total), 0) as total
#                FROM ai_calls WHERE session_id = %s""",
#             (session_id,),
#         )
#         total = cursor.fetchone()["total"]

#         cursor.execute(
#             "UPDATE sessions SET tokens_total = %s WHERE id = %s",
#             (total, session_id),
#         )


# # ---------------------------------------------------------------------------
# # Save Product Event
# # ---------------------------------------------------------------------------
# def save_product_event(session_id, message_id, product_id, event_type):
#     with get_db() as (conn, cursor):
#         cursor.execute(
#             """INSERT INTO product_events
#                (session_id, message_id, product_id, event_type, created_at)
#                VALUES (%s,%s,%s,%s,%s)""",
#             (session_id, message_id, product_id, event_type, _now()),
#         )


# # ---------------------------------------------------------------------------
# # Get Cart Events
# # ---------------------------------------------------------------------------
# def get_cart_events(range_):
#     if range_ == "daily":
#         threshold = "CURDATE()"
#     elif range_ == "weekly":
#         threshold = "DATE_SUB(CURDATE(), INTERVAL 6 DAY)"
#     else:
#         threshold = "DATE_FORMAT(CURDATE(), '%Y-%m-01')"

#     with get_db() as (conn, cursor):
#         cursor.execute(
#             f"""SELECT product_id, session_id, created_at
#                 FROM product_events
#                 WHERE event_type = 'add_to_cart'
#                   AND DATE(created_at) >= {threshold}
#                 ORDER BY created_at DESC"""
#         )
#         rows = cursor.fetchall()

#         cursor.execute(
#             f"""SELECT products FROM messages
#                 WHERE products IS NOT NULL AND products <> '[]'
#                   AND DATE(created_at) >= DATE_SUB({threshold}, INTERVAL 1 DAY)
#                 ORDER BY id DESC
#                 LIMIT 5000"""
#         )
#         lookup = _build_product_lookup(cursor.fetchall())

#     product_map = {}
#     session_set = set()

#     for row in rows:
#         pid = row["product_id"] or "unknown"
#         if pid not in product_map:
#             product_map[pid] = {"count": 0, "last_added": None}

#         product_map[pid]["count"] += 1

#         if product_map[pid]["last_added"] is None:
#             product_map[pid]["last_added"] = _dt_str(row["created_at"])

#         if row["session_id"]:
#             session_set.add(row["session_id"])

#     by_product = sorted(
#         [
#             {"product_id": k, **v, "details": _product_details(lookup, k)}
#             for k, v in product_map.items()
#         ],
#         key=lambda x: x["count"],
#         reverse=True,
#     )

#     return {
#         "status": "success",
#         "total_events": len(rows),
#         "unique_products": len(product_map),
#         "unique_sessions": len(session_set),
#         "by_product": by_product,
#     }


# # ---------------------------------------------------------------------------
# # Get Click Events ("View details" clicks) - same shape as get_cart_events
# # ---------------------------------------------------------------------------
# def get_click_events(range_):
#     if range_ == "daily":
#         threshold = "CURDATE()"
#     elif range_ == "weekly":
#         threshold = "DATE_SUB(CURDATE(), INTERVAL 6 DAY)"
#     else:
#         threshold = "DATE_FORMAT(CURDATE(), '%Y-%m-01')"

#     with get_db() as (conn, cursor):
#         cursor.execute(
#             f"""SELECT product_id, session_id, created_at
#                 FROM product_events
#                 WHERE event_type = 'view_details'
#                   AND DATE(created_at) >= {threshold}
#                 ORDER BY created_at DESC"""
#         )
#         rows = cursor.fetchall()

#         # product details (title, image, sku...) saved with the chat messages
#         cursor.execute(
#             f"""SELECT products FROM messages
#                 WHERE products IS NOT NULL AND products <> '[]'
#                   AND DATE(created_at) >= DATE_SUB({threshold}, INTERVAL 1 DAY)
#                 ORDER BY id DESC
#                 LIMIT 5000"""
#         )
#         lookup = _build_product_lookup(cursor.fetchall())

#     product_map = {}
#     session_set = set()

#     for row in rows:
#         pid = row["product_id"] or "unknown"
#         if pid not in product_map:
#             product_map[pid] = {"count": 0, "last_clicked": None}

#         product_map[pid]["count"] += 1

#         if product_map[pid]["last_clicked"] is None:
#             product_map[pid]["last_clicked"] = _dt_str(row["created_at"])

#         if row["session_id"]:
#             session_set.add(row["session_id"])

#     by_product = sorted(
#         [
#             {"product_id": k, **v, "details": _product_details(lookup, k)}
#             for k, v in product_map.items()
#         ],
#         key=lambda x: x["count"],
#         reverse=True,
#     )

#     return {
#         "status": "success",
#         "total_events": len(rows),
#         "unique_products": len(product_map),
#         "unique_sessions": len(session_set),
#         "by_product": by_product,
#     }


# def _map_intent(intent):
#     allowed = {"product_search", "troubleshooting", "fallback"}
#     i = (intent or "").strip().lower()
#     return i if i in allowed else "fallback"


# def _bucket_expr(range_: str) -> tuple[str, str]:
#     if range_ == "daily":
#         return "%Y-%m-%d %H:00", "CURDATE()"
#     if range_ == "weekly":
#         return "%Y-%m-%d", "DATE_SUB(CURDATE(), INTERVAL 6 DAY)"
#     return "%Y-%m-%d", "DATE_FORMAT(CURDATE(), '%Y-%m-01')"


# def get_overview(range_: str) -> dict:
#     from datetime import datetime, timedelta

#     bucket_fmt, threshold = _bucket_expr(range_)
#     INTENTS = (
#         "product_search",
#         "compatibility",
#         "troubleshooting",
#         "generic_product",
#         "fallback",
#     )

#     def _generate_date_range(start_date, end_date):
#         cur = start_date
#         while cur <= end_date:
#             yield cur.strftime("%Y-%m-%d")
#             cur += timedelta(days=1)

#     with get_db() as (conn, cursor):

#         # 1. Scenario counts
#         cursor.execute(
#             f"""SELECT first_intent as intent, COUNT(*) as cnt
#                 FROM sessions
#                 WHERE DATE(first_message_at) >= {threshold}
#                   AND first_intent IS NOT NULL
#                 GROUP BY first_intent"""
#         )
#         rows = cursor.fetchall()

#         scenario_counts = {k: 0 for k in INTENTS}
#         for r in rows:
#             key = r["intent"] if r["intent"] in INTENTS else "fallback"
#             scenario_counts[key] += r["cnt"]

#         # 2. Intent timeseries
#         cursor.execute(
#             f"""SELECT DATE_FORMAT(first_message_at, '{bucket_fmt}') as bucket,
#                        first_intent as intent,
#                        COUNT(*) as cnt
#                 FROM sessions
#                 WHERE DATE(first_message_at) >= {threshold}
#                   AND first_intent IS NOT NULL
#                 GROUP BY bucket, first_intent
#                 ORDER BY bucket"""
#         )
#         ts_rows = cursor.fetchall()

#         bucket_map = {}
#         labels = []

#         for r in ts_rows:
#             b = r["bucket"]
#             if b not in bucket_map:
#                 bucket_map[b] = {}
#                 labels.append(b)

#             key = r["intent"] if r["intent"] in INTENTS else "fallback"
#             bucket_map[b][key] = r["cnt"]

#         # Fill missing dates
#         if range_ in ("weekly", "monthly"):
#             today = datetime.now()
#             start = (
#                 today - timedelta(days=6)
#                 if range_ == "weekly"
#                 else today.replace(day=1)
#             )

#             labels = list(_generate_date_range(start, today))
#             for lbl in labels:
#                 if lbl not in bucket_map:
#                     bucket_map[lbl] = {}

#         # Build series
#         series = {}
#         for lbl in labels:
#             for k in INTENTS:
#                 series.setdefault(k, []).append(bucket_map[lbl].get(k, 0))

#         # 3. Session timeseries
#         cursor.execute(
#             f"""SELECT DATE_FORMAT(first_message_at, '{bucket_fmt}') as bucket,
#                        COUNT(*) as cnt
#                 FROM sessions
#                 WHERE DATE(first_message_at) >= {threshold}
#                 GROUP BY bucket
#                 ORDER BY bucket"""
#         )
#         sess_rows = cursor.fetchall()

#         sess_labels = [r["bucket"] for r in sess_rows]
#         sess_counts = [r["cnt"] for r in sess_rows]

#     return {
#         "status": "success",
#         "scenario_counts": scenario_counts,
#         "intent_timeseries": {"labels": labels, "series": series},
#         "session_timeseries": {"labels": sess_labels, "counts": sess_counts},
#     }


# def get_sessions_for_bucket(range_: str, bucket: str):
#     bucket_fmt, threshold = _bucket_expr(range_)

#     with get_db() as (conn, cursor):

#         if bucket:
#             cursor.execute(
#                 f"""SELECT * FROM sessions
#                     WHERE DATE_FORMAT(first_message_at, '{bucket_fmt}') = %s
#                     ORDER BY first_message_at ASC""",
#                 (bucket,),
#             )
#         else:
#             cursor.execute(
#                 f"""SELECT * FROM sessions
#                     WHERE DATE(first_message_at) >= {threshold}
#                     ORDER BY first_message_at ASC"""
#             )

#         sess_rows = cursor.fetchall()

#         raw = []
#         for s in sess_rows:

#             cursor.execute(
#                 """SELECT * FROM messages
#                    WHERE session_id = %s ORDER BY id""",
#                 (s["id"],),
#             )
#             msgs = cursor.fetchall()

#             cursor.execute(
#                 "SELECT DISTINCT model FROM ai_calls WHERE session_id = %s", (s["id"],)
#             )
#             model_rows = cursor.fetchall()

#             raw.append(
#                 {
#                     "session_id": s["id"],
#                     "first_message_at": _dt_str(s["first_message_at"]),
#                     "last_message_at": _dt_str(s["last_message_at"]),
#                     "message_count": s["message_count"],
#                     "first_intent": s["first_intent"],
#                     "tokens_total": s["tokens_total"] or 0,
#                     "duration_seconds": s["duration_seconds"] or 0,
#                     "model_names": [r["model"] for r in model_rows],
#                     "messages": [
#                         {
#                             "id": m["id"],
#                             "created_at": _dt_str(m["created_at"]),
#                             "user_message": m["user_message"],
#                             "ai_message": m["ai_message"],
#                             "intent": m["intent"],
#                             "stage": m["stage"],
#                             "suggestions": json.loads(m["suggestions"] or "[]"),
#                             "products": json.loads(m["products"] or "[]"),
#                             "tokens_input": m["tokens_input"],
#                             "tokens_output": m["tokens_output"],
#                         }
#                         for m in msgs
#                     ],
#                 }
#             )

#     return raw


# def get_ai_calls_for_session(session_id: str):
#     with get_db() as (conn, cursor):
#         cursor.execute(
#             """SELECT message_id, call_type, model,
#                       tokens_input, tokens_output, tokens_total
#                FROM ai_calls
#                WHERE session_id = %s
#                ORDER BY id""",
#             (session_id,),
#         )
#         rows = cursor.fetchall()

#     grouped = {}
#     for r in rows:
#         grouped.setdefault(r["message_id"], []).append(r)

#     return grouped


# def backfill_ai_call_message_id(session_id: str, message_id: int):
#     with get_db() as (conn, cursor):
#         cursor.execute(
#             """UPDATE ai_calls
#                SET message_id = %s
#                WHERE session_id = %s AND message_id IS NULL""",
#             (message_id, session_id),
#         )

# def update_ai_message(message_id: int, ai_message: str):
#     if not message_id:
#         return
#     with get_db() as (conn, cursor):
#         cursor.execute(
#             "UPDATE messages SET ai_message = %s WHERE id = %s",
#             (ai_message, message_id),
#         )


# def save_chat_rating(session_id: str, rating: int, message_id=None):
#     ensure_session(session_id)
#     now = _now()
#     with get_db() as (conn, cursor):
#         cursor.execute(
#             """INSERT INTO chat_ratings
#                (session_id, message_id, rating, created_at, updated_at)
#                VALUES (%s,%s,%s,%s,%s)
#                ON DUPLICATE KEY UPDATE
#                  rating = VALUES(rating),
#                  message_id = VALUES(message_id),
#                  updated_at = VALUES(updated_at)""",
#             (session_id, message_id, rating, now, now),
#         )

import json
import logging
import re
import mysql.connector
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from config import Config

logger = logging.getLogger(__name__)

# 🔥 UPDATE THESE
DB_CONFIG = {
    "host": Config.HOST,
    "user": Config.DATABASE_USER,
    "password": Config.DATABASE_PASSWORD,
    "database": Config.DATABASE,
}


def _table_column_names(cursor, table: str) -> set:
    cursor.execute(
        """SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s""",
        (table,),
    )
    return {r["COLUMN_NAME"] for r in cursor.fetchall()}


def _ensure_content_generation_schema(cursor):
    """ALTER existing installs when new content-generation columns were added."""
    cursor.execute(
        """SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES
           WHERE TABLE_SCHEMA = DATABASE()
             AND TABLE_NAME IN ('generated_content', 'product_history')"""
    )
    have = {r["TABLE_NAME"] for r in cursor.fetchall()}
    if "generated_content" in have:
        cols = _table_column_names(cursor, "generated_content")
        for col, ddl in (
            ("appliance_type", "VARCHAR(100)"),
            ("batch_id", "VARCHAR(36)"),
            ("product_image_url", "VARCHAR(1024)"),
        ):
            if col not in cols:
                cursor.execute(
                    f"ALTER TABLE generated_content ADD COLUMN `{col}` {ddl}"
                )
                logger.info("migration: added generated_content.%s", col)
    if "product_history" in have:
        cols = _table_column_names(cursor, "product_history")
        for col, ddl in (
            ("batch_id", "VARCHAR(36)"),
            ("product_image_url", "VARCHAR(1024)"),
            ("shopify_url", "VARCHAR(1024)"),
        ):
            if col not in cols:
                cursor.execute(f"ALTER TABLE product_history ADD COLUMN `{col}` {ddl}")
                logger.info("migration: added product_history.%s", col)


def init_db():
    from db_setup import ensure_tables, setup_database

    if DB_CONFIG.get("database"):
        setup_database(
            host=DB_CONFIG.get("host"),
            user=DB_CONFIG.get("user"),
            password=DB_CONFIG.get("password"),
            database=DB_CONFIG.get("database"),
        )
    else:
        with get_db() as (conn, cursor):
            ensure_tables(cursor)

    logger.info("MySQL tables initialized successfully ✅")


# ---------------------------------------------------------------------------
# Connection helper
# ---------------------------------------------------------------------------
@contextmanager
def get_db():
    conn = mysql.connector.connect(**DB_CONFIG)
    cursor = conn.cursor(dictionary=True)
    try:
        yield conn, cursor
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _dt_str(v):
    """DATETIME -> 'YYYY-MM-DD HH:MM:SS'.
    Flask's jsonify turns a raw datetime into an RFC-822 string
    ('Tue, 20 Oct 2026 10:00:00 GMT') which analytics.html could not parse,
    so every date showed 'Invalid Date'."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    return str(v)


def _active_shop_for_db(shop: str | None = None) -> str | None:
    raw = str(shop or Config.get_active_shop_key() or "").strip()
    if not raw:
        return None
    resolved = Config.resolve_shop_key(raw)
    return resolved or raw.lower()


def _normalize_shop_filter(shop: str | None) -> str | None:
    raw = str(shop or "").strip().lower()
    if not raw or raw == "all":
        return None
    if raw in ("_unassigned", "unassigned", "none", "legacy"):
        return "_unassigned"
    return Config.resolve_shop_key(raw, apply_override=False) or raw


def _shop_where_sql(shop_filter: str | None, col_expr: str = "shop") -> tuple[str, tuple]:
    if not shop_filter:
        return "", ()
    if shop_filter == "_unassigned":
        return f" AND COALESCE(NULLIF({col_expr}, ''), '') = ''", ()
    return f" AND LOWER(COALESCE({col_expr}, '')) = %s", (shop_filter,)


def _shop_meta(shop_key: str | None) -> tuple[str, str]:
    """Return (display_label, primary_hex) for a store key."""
    key = (shop_key or "").strip().lower()
    if not key or key == "_unassigned":
        return "Unassigned", "#6b8493"
    cfg = Config.SHOPIFY_STORES.get(key) or {}
    store_dom = (cfg.get("store") or "").strip()
    label = store_dom.split(".")[0] if store_dom else key
    color = ((cfg.get("theme") or {}).get("primary") or "#0aa6b4").strip()
    return label or key, color


def _product_url(p, shop_key: str | None = None):
    """Store page for a saved product card resolved against that session's store."""
    for u_field in ("redirect_url", "url", "search_url"):
        u = str(p.get(u_field) or "").strip()
        if u.lower().startswith(("http://", "https://")):
            return u
    handle = (p.get("handle") or "").strip()
    if handle:
        key = _normalize_shop_filter(shop_key)
        cfg = Config.SHOPIFY_STORES.get(key) if key and key != "_unassigned" else None
        pub = ((cfg or {}).get("public_url") or "").strip().rstrip("/")
        if pub:
            return f"{pub}/products/{handle}"
    return None


def _build_product_lookup(msg_rows):
    """Map product_id / sku / handle -> display details, from messages.products JSON.
    msg_rows are newest-first, so the first hit for a key is the latest version."""
    lookup = {}
    for r in msg_rows:
        row_shop = r.get("shop")
        try:
            items = json.loads(r["products"] or "[]")
        except Exception:
            continue
        for p in items:
            if not isinstance(p, dict):
                continue
            details = {
                "title": p.get("title"),
                "sku": p.get("sku"),
                "vendor": p.get("vendor"),
                "price": p.get("price"),
                "image": p.get("image"),
                "handle": p.get("handle"),
                "product_type": p.get("product_type"),
                "short_reason": p.get("short_reason"),
                "url": _product_url(p, row_shop),
                "shop": row_shop or "",
            }
            for key in (p.get("product_id"), p.get("sku"), p.get("handle")):
                if key:
                    lookup.setdefault(str(key).strip().lower(), details)
    return lookup


def _product_details(lookup, pid):
    return lookup.get(str(pid or "").strip().lower())


def ensure_session(session_id: str, shop: str | None = None):
    shop_key = _active_shop_for_db(shop)
    with get_db() as (conn, cursor):
        cursor.execute(
            """INSERT INTO sessions (id, shop, first_message_at, last_message_at)
               VALUES (%s, %s, %s, %s)
               ON DUPLICATE KEY UPDATE
                 shop = COALESCE(NULLIF(shop, ''), VALUES(shop))""",
            (session_id, shop_key, _now(), _now()),
        )


# ---------------------------------------------------------------------------
# Save Message
# ---------------------------------------------------------------------------
def save_message(
    *,
    session_id,
    user_message,
    ai_message,
    intent,
    stage,
    entities,
    suggestions=None,
    products=None,
    tokens_input=0,
    tokens_output=0,
    shop=None,
):
    shop_key = _active_shop_for_db(shop)
    ensure_session(session_id, shop=shop_key)
    now = _now()

    with get_db() as (conn, cursor):
        cursor.execute(
            """INSERT INTO messages
               (session_id, created_at, user_message, ai_message,
                intent, stage, entities, suggestions, products,
                tokens_input, tokens_output)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                session_id,
                now,
                user_message,
                ai_message,
                intent,
                stage,
                json.dumps(entities),
                json.dumps(suggestions or []),
                json.dumps(products or []),
                tokens_input,
                tokens_output,
            ),
        )

        message_id = cursor.lastrowid

        cursor.execute(
            """UPDATE sessions SET
               last_message_at = %s,
               message_count = message_count + 1,
               tokens_total = tokens_total + %s,
               duration_seconds = TIMESTAMPDIFF(SECOND, first_message_at, %s),
               first_intent = COALESCE(first_intent, %s),
               shop = COALESCE(NULLIF(shop, ''), %s)
               WHERE id = %s""",
            (now, tokens_input + tokens_output, now, intent, shop_key, session_id),
        )

    return message_id


# ---------------------------------------------------------------------------
# Save Products
# ---------------------------------------------------------------------------
def save_products(session_id, message_id, catalog_products, ai_suggestions):
    now = _now()
    rows = []

    for p in catalog_products:
        rows.append(
            (
                session_id,
                message_id,
                now,
                "shopify",
                p.get("objectID") or p.get("id"),
                p.get("title"),
                p.get("sku"),
                str(p.get("price", "")),
                p.get("vendor"),
                json.dumps(p.get("availability") or {}),
            )
        )

    for s in ai_suggestions:
        full = s.get("full_product") or {}
        rows.append(
            (
                session_id,
                message_id,
                now,
                s.get("source", "ai_suggestion"),
                s.get("part_number") or full.get("objectID"),
                s.get("name") or full.get("title"),
                s.get("part_number") or full.get("sku"),
                str(full.get("price", "")),
                s.get("vendor") or full.get("vendor"),
                json.dumps(full.get("availability") or {}),
            )
        )

    if not rows:
        return

    with get_db() as (conn, cursor):
        cursor.executemany(
            """INSERT INTO products_shown
               (session_id, message_id, created_at, source,
                product_id, title, sku, price, vendor, availability)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            rows,
        )


# ---------------------------------------------------------------------------
# Save AI Call
# ---------------------------------------------------------------------------
def save_ai_call(
    *,
    session_id,
    message_id,
    call_type,
    model,
    prompt,
    response,
    tokens_input=0,
    tokens_output=0,
    source=None,
    site=None,
):
    tokens_total = tokens_input + tokens_output
    source_val = (str(source or "").strip().lower() or "chatbot")[:64]
    site_val = str(site or "").strip()
    if not site_val and Config.has_active_shop():
        try:
            site_val = (Config.get_shopify_config().get("store") or "").strip()
        except Exception:
            site_val = ""
    site_val = site_val[:128] or None

    with get_db() as (conn, cursor):
        cursor.execute(
            """INSERT INTO ai_calls
               (session_id, message_id, created_at, call_type, source, site, model,
                prompt, response, tokens_input, tokens_output, tokens_total)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                session_id,
                message_id,
                _now(),
                call_type,
                source_val,
                site_val,
                model,
                prompt,
                response,
                tokens_input,
                tokens_output,
                tokens_total,
            ),
        )

        cursor.execute(
            """SELECT COALESCE(SUM(tokens_total), 0) as total
               FROM ai_calls WHERE session_id = %s""",
            (session_id,),
        )
        total = cursor.fetchone()["total"]

        cursor.execute(
            "UPDATE sessions SET tokens_total = %s WHERE id = %s",
            (total, session_id),
        )


# ---------------------------------------------------------------------------
# Save Product Event
# ---------------------------------------------------------------------------
def save_product_event(session_id, message_id, product_id, event_type, shop=None):
    shop_key = _active_shop_for_db(shop)
    with get_db() as (conn, cursor):
        cursor.execute(
            """INSERT INTO product_events
               (session_id, shop, message_id, product_id, event_type, created_at)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (session_id, shop_key, message_id, product_id, event_type, _now()),
        )


def _get_product_events(
    range_,
    start,
    end,
    event_type: str,
    time_field: str,
    shop=None,
    page: int = 1,
    page_size: int = 10,
    sort: str = "most_clicks",
    q: str = "",
):
    _, threshold, upper = _bucket_expr(range_, start, end)
    pe_date_sql = _date_bounds_sql(range_, start, end, "pe.created_at")
    shop_filter = _normalize_shop_filter(shop)
    eff_shop_expr = "COALESCE(NULLIF(pe.shop, ''), NULLIF(s.shop, ''))"
    shop_sql, shop_params = _shop_where_sql(shop_filter, eff_shop_expr)
    msg_shop_sql, msg_shop_params = _shop_where_sql(shop_filter, "s.shop")

    page = max(1, int(page or 1))
    page_size = min(100, max(1, int(page_size or 10)))
    sort_norm = str(sort or "most_clicks").strip().lower()
    q_norm = str(q or "").strip().lower()

    with get_db() as (conn, cursor):
        cursor.execute(
            f"""SELECT COUNT(*) AS total_events,
                       COUNT(DISTINCT pe.product_id) AS unique_products,
                       COUNT(DISTINCT pe.session_id) AS unique_sessions
                FROM product_events pe
                LEFT JOIN sessions s ON s.id = pe.session_id
                WHERE pe.event_type = %s
                  AND {pe_date_sql}
                  {shop_sql}""",
            (event_type, *shop_params),
        )
        kpi_row = cursor.fetchone() or {}
        total_events = int(kpi_row.get("total_events") or 0)
        unique_products = int(kpi_row.get("unique_products") or 0)
        unique_sessions = int(kpi_row.get("unique_sessions") or 0)

        order_map = {
            "most_clicks": "cnt DESC, last_event_at DESC",
            "least_clicks": "cnt ASC, last_event_at DESC",
            "latest": "last_event_at DESC, cnt DESC",
            "oldest": "last_event_at ASC, cnt DESC",
        }
        order_sql = order_map.get(sort_norm, order_map["most_clicks"])
        shop_group_expr = "LOWER(COALESCE(NULLIF(pe.shop, ''), NULLIF(s.shop, ''), ''))"

        if q_norm:
            cursor.execute(
                f"""SELECT COALESCE(NULLIF(pe.product_id, ''), 'unknown') AS product_id,
                           {shop_group_expr} AS row_shop,
                           COUNT(*) AS cnt,
                           MAX(pe.created_at) AS last_event_at
                    FROM product_events pe
                    LEFT JOIN sessions s ON s.id = pe.session_id
                    WHERE pe.event_type = %s
                      AND {pe_date_sql}
                      {shop_sql}
                    GROUP BY row_shop, COALESCE(NULLIF(pe.product_id, ''), 'unknown')
                    ORDER BY {order_sql}""",
                (event_type, *shop_params),
            )
            grouped_rows = cursor.fetchall() or []
        else:
            cursor.execute(
                f"""SELECT COUNT(*) AS total_groups FROM (
                        SELECT 1
                        FROM product_events pe
                        LEFT JOIN sessions s ON s.id = pe.session_id
                        WHERE pe.event_type = %s
                          AND {pe_date_sql}
                          {shop_sql}
                        GROUP BY {shop_group_expr}, COALESCE(NULLIF(pe.product_id, ''), 'unknown')
                    ) g""",
                (event_type, *shop_params),
            )
            total_groups = int((cursor.fetchone() or {}).get("total_groups") or 0)
            offset = (page - 1) * page_size
            cursor.execute(
                f"""SELECT COALESCE(NULLIF(pe.product_id, ''), 'unknown') AS product_id,
                           {shop_group_expr} AS row_shop,
                           COUNT(*) AS cnt,
                           MAX(pe.created_at) AS last_event_at,
                           MAX(pe.session_id) AS sample_sid
                    FROM product_events pe
                    LEFT JOIN sessions s ON s.id = pe.session_id
                    WHERE pe.event_type = %s
                      AND {pe_date_sql}
                      {shop_sql}
                    GROUP BY row_shop, COALESCE(NULLIF(pe.product_id, ''), 'unknown')
                    ORDER BY {order_sql}
                    LIMIT %s OFFSET %s""",
                (event_type, *shop_params, page_size, offset),
            )
            grouped_rows = cursor.fetchall() or []

        if not grouped_rows:
            lookup = {}
        elif not q_norm:
            sample_sids = list(
                dict.fromkeys(
                    str(r.get("sample_sid") or "").strip()
                    for r in grouped_rows
                    if r.get("sample_sid")
                )
            )
            if sample_sids:
                sid_placeholders = ", ".join(["%s"] * len(sample_sids))
                cursor.execute(
                    f"""SELECT m.products, s.shop AS shop
                        FROM messages m
                        LEFT JOIN sessions s ON s.id = m.session_id
                        WHERE m.session_id IN ({sid_placeholders})
                          AND m.products IS NOT NULL AND m.products <> '[]'
                        ORDER BY m.id DESC""",
                    tuple(sample_sids),
                )
                lookup = _build_product_lookup(cursor.fetchall())
            else:
                lookup = {}
        else:
            cursor.execute(
                f"""SELECT m.products, s.shop AS shop
                    FROM messages m
                    LEFT JOIN sessions s ON s.id = m.session_id
                    WHERE m.products IS NOT NULL AND m.products <> '[]'
                      AND DATE(m.created_at) >= DATE_SUB({threshold}, INTERVAL 1 DAY)
                      AND DATE(m.created_at) <= {upper}
                      {msg_shop_sql}
                    ORDER BY m.id DESC
                    LIMIT 1000""",
                msg_shop_params,
            )
            lookup = _build_product_lookup(cursor.fetchall())

    items = []
    for row in grouped_rows:
        pid = row["product_id"] or "unknown"
        row_shop = (row.get("row_shop") or "").strip().lower()
        shop_label, shop_color = _shop_meta(row_shop or "_unassigned")
        details = _product_details(lookup, pid)
        if q_norm:
            det_map = details or {}
            hay = " ".join(
                [
                    str(pid),
                    str(det_map.get("sku") or ""),
                    str(det_map.get("title") or ""),
                    str(shop_label if row_shop else ""),
                    str(row_shop),
                ]
            ).lower()
            if q_norm not in hay:
                continue
        items.append(
            {
                "product_id": pid,
                "count": int(row.get("cnt") or 0),
                time_field: _dt_str(row.get("last_event_at")),
                "shop": row_shop,
                "shop_label": shop_label if row_shop else "",
                "shop_color": shop_color,
                "details": details,
            }
        )

    if q_norm:
        total_items = len(items)
        total_pages = max(1, (total_items + page_size - 1) // page_size)
        page = min(page, total_pages)
        offset = (page - 1) * page_size
        by_product = items[offset : offset + page_size]
    else:
        total_items = total_groups
        total_pages = max(1, (total_items + page_size - 1) // page_size)
        if page > total_pages:
            page = total_pages
        by_product = items

    return {
        "status": "success",
        "total_events": total_events,
        "unique_products": unique_products,
        "unique_sessions": unique_sessions,
        "total_items": total_items,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "by_product": by_product,
    }


# ---------------------------------------------------------------------------
# Get Cart Events
# ---------------------------------------------------------------------------
def get_cart_events(
    range_,
    start=None,
    end=None,
    shop=None,
    page: int = 1,
    page_size: int = 10,
    sort: str = "most_clicks",
    q: str = "",
):
    return _get_product_events(
        range_,
        start,
        end,
        "add_to_cart",
        "last_added",
        shop=shop,
        page=page,
        page_size=page_size,
        sort=sort,
        q=q,
    )


# ---------------------------------------------------------------------------
# Get Click Events ("View details" clicks) - same shape as get_cart_events
# ---------------------------------------------------------------------------
def get_click_events(
    range_,
    start=None,
    end=None,
    shop=None,
    page: int = 1,
    page_size: int = 10,
    sort: str = "most_clicks",
    q: str = "",
):
    return _get_product_events(
        range_,
        start,
        end,
        "view_details",
        "last_clicked",
        shop=shop,
        page=page,
        page_size=page_size,
        sort=sort,
        q=q,
    )


def _map_intent(intent):
    allowed = {"product_search", "troubleshooting", "fallback"}
    i = (intent or "").strip().lower()
    return i if i in allowed else "fallback"


def _date_bounds_sql(range_: str, start, end, col_expr: str) -> str:
    """Return an index-friendly (sargable) SQL DATETIME range predicate for col_expr."""
    if range_ == "custom" and start and end:
        datetime.strptime(start, "%Y-%m-%d")
        datetime.strptime(end, "%Y-%m-%d")
        return f"{col_expr} >= '{start} 00:00:00' AND {col_expr} <= '{end} 23:59:59'"
    if range_ == "weekly":
        return f"{col_expr} >= DATE_SUB(CURDATE(), INTERVAL 6 DAY)"
    if range_ == "monthly":
        return f"{col_expr} >= DATE_FORMAT(CURDATE(), '%Y-%m-01')"
    return f"{col_expr} >= CURDATE()"


def _bucket_expr(range_: str, start=None, end=None) -> tuple[str, str, str]:
    """Returns (bucket_fmt, lower_bound_sql, upper_bound_sql).

    Built-in ranges have no upper limit (far-future literal, so behaviour is
    unchanged). For range_ == "custom", start/end are 'YYYY-MM-DD' strings;
    a single-day custom range is bucketed hourly, a multi-day range daily.
    """
    OPEN_END = "'9999-12-31'"
    if range_ == "custom" and start and end:
        # validate again here — these values are placed into the SQL text
        datetime.strptime(start, "%Y-%m-%d")
        datetime.strptime(end, "%Y-%m-%d")
        fmt = "%Y-%m-%d %H:00" if start == end else "%Y-%m-%d"
        return fmt, f"'{start}'", f"'{end}'"
    if range_ == "weekly":
        return "%Y-%m-%d", "DATE_SUB(CURDATE(), INTERVAL 6 DAY)", OPEN_END
    if range_ == "monthly":
        return "%Y-%m-%d", "DATE_FORMAT(CURDATE(), '%Y-%m-01')", OPEN_END
    return "%Y-%m-%d %H:00", "CURDATE()", OPEN_END  # daily (and fallback)


def get_overview(range_: str, start=None, end=None, shop=None) -> dict:
    from datetime import datetime, timedelta

    bucket_fmt, threshold, upper = _bucket_expr(range_, start, end)
    sess_date_sql = _date_bounds_sql(range_, start, end, "first_message_at")
    pe_date_sql = _date_bounds_sql(range_, start, end, "pe.created_at")
    shop_filter = _normalize_shop_filter(shop)
    shop_sql, shop_params = _shop_where_sql(shop_filter, "shop")
    INTENTS = (
        "product_search",
        "compatibility",
        "troubleshooting",
        "generic_product",
        "fallback",
    )

    def _generate_date_range(start_date, end_date):
        cur = start_date
        while cur <= end_date:
            yield cur.strftime("%Y-%m-%d")
            cur += timedelta(days=1)

    with get_db() as (conn, cursor):

        # 1. Scenario counts
        cursor.execute(
            f"""SELECT first_intent as intent, COUNT(*) as cnt
                FROM sessions
                WHERE {sess_date_sql}
                  AND first_intent IS NOT NULL
                  {shop_sql}
                GROUP BY first_intent""",
            shop_params,
        )
        rows = cursor.fetchall()

        scenario_counts = {k: 0 for k in INTENTS}
        for r in rows:
            key = r["intent"] if r["intent"] in INTENTS else "fallback"
            scenario_counts[key] += r["cnt"]

        # 2. Intent timeseries
        cursor.execute(
            f"""SELECT DATE_FORMAT(first_message_at, '{bucket_fmt}') as bucket,
                       first_intent as intent,
                       COUNT(*) as cnt
                FROM sessions
                WHERE {sess_date_sql}
                  AND first_intent IS NOT NULL
                  {shop_sql}
                GROUP BY bucket, first_intent
                ORDER BY bucket""",
            shop_params,
        )
        ts_rows = cursor.fetchall()

        bucket_map = {}
        labels = []

        for r in ts_rows:
            b = r["bucket"]
            if b not in bucket_map:
                bucket_map[b] = {}
                labels.append(b)

            key = r["intent"] if r["intent"] in INTENTS else "fallback"
            bucket_map[b][key] = r["cnt"]

        # Fill missing dates
        fill_start = fill_end = None
        if range_ in ("weekly", "monthly"):
            fill_end = datetime.now()
            fill_start = (
                fill_end - timedelta(days=6)
                if range_ == "weekly"
                else fill_end.replace(day=1)
            )
        elif range_ == "custom" and start and end and start != end:
            fill_start = datetime.strptime(start, "%Y-%m-%d")
            fill_end = datetime.strptime(end, "%Y-%m-%d")

        if fill_start:
            labels = list(_generate_date_range(fill_start, fill_end))
            for lbl in labels:
                if lbl not in bucket_map:
                    bucket_map[lbl] = {}

        # Build series
        series = {}
        for lbl in labels:
            for k in INTENTS:
                series.setdefault(k, []).append(bucket_map[lbl].get(k, 0))

        # 3. Session timeseries
        cursor.execute(
            f"""SELECT DATE_FORMAT(first_message_at, '{bucket_fmt}') as bucket,
                       COUNT(*) as cnt
                FROM sessions
                WHERE {sess_date_sql}
                  {shop_sql}
                GROUP BY bucket
                ORDER BY bucket""",
            shop_params,
        )
        sess_rows = cursor.fetchall()

        sess_labels = [r["bucket"] for r in sess_rows]
        sess_counts = [r["cnt"] for r in sess_rows]

        # 4. Store-wise breakdown across configured stores (+ any legacy/unassigned)
        cursor.execute(
            f"""SELECT COALESCE(NULLIF(LOWER(shop), ''), '_unassigned') as shop_key,
                       COUNT(*) as sessions,
                       COALESCE(SUM(message_count), 0) as messages,
                       COALESCE(SUM(tokens_total), 0) as tokens_total
                FROM sessions
                WHERE {sess_date_sql}
                GROUP BY shop_key"""
        )
        store_sess_rows = cursor.fetchall()

        cursor.execute(
            f"""SELECT COALESCE(NULLIF(LOWER(COALESCE(NULLIF(pe.shop, ''), s.shop)), ''), '_unassigned') as shop_key,
                       pe.event_type,
                       COUNT(*) as cnt
                FROM product_events pe
                LEFT JOIN sessions s ON s.id = pe.session_id
                WHERE pe.event_type IN ('add_to_cart', 'view_details')
                  AND {pe_date_sql}
                GROUP BY shop_key, pe.event_type"""
        )
        store_ev_rows = cursor.fetchall()

    store_map = {}
    for sk, cfg in Config.SHOPIFY_STORES.items():
        if not Config.has_active_shop(sk):
            continue
        lbl, col = _shop_meta(sk)
        store_map[sk] = {
            "shop": sk,
            "label": lbl,
            "domain": (cfg.get("store") or "").strip(),
            "color": col,
            "sessions": 0,
            "messages": 0,
            "tokens_total": 0,
            "cart_clicks": 0,
            "view_clicks": 0,
        }

    def _ensure_store_slot(sk: str):
        if sk not in store_map:
            lbl, col = _shop_meta(sk)
            cfg = Config.SHOPIFY_STORES.get(sk) or {}
            store_map[sk] = {
                "shop": sk,
                "label": lbl,
                "domain": (cfg.get("store") or "").strip(),
                "color": col,
                "sessions": 0,
                "messages": 0,
                "tokens_total": 0,
                "cart_clicks": 0,
                "view_clicks": 0,
            }
        return store_map[sk]

    for r in store_sess_rows:
        sk = r["shop_key"]
        slot = _ensure_store_slot(sk)
        slot["sessions"] = int(r["sessions"] or 0)
        slot["messages"] = int(r["messages"] or 0)
        slot["tokens_total"] = int(r["tokens_total"] or 0)

    for r in store_ev_rows:
        sk = r["shop_key"]
        slot = _ensure_store_slot(sk)
        if r["event_type"] == "add_to_cart":
            slot["cart_clicks"] = int(r["cnt"] or 0)
        elif r["event_type"] == "view_details":
            slot["view_clicks"] = int(r["cnt"] or 0)

    store_breakdown = [
        v
        for k, v in store_map.items()
        if k != "_unassigned"
        or v["sessions"] > 0
        or v["cart_clicks"] > 0
        or v["view_clicks"] > 0
    ]

    return {
        "status": "success",
        "scenario_counts": scenario_counts,
        "intent_timeseries": {"labels": labels, "series": series},
        "session_timeseries": {"labels": sess_labels, "counts": sess_counts},
        "store_breakdown": store_breakdown,
    }


def get_sessions_for_bucket(
    range_: str,
    bucket: str,
    start=None,
    end=None,
    shop=None,
    *,
    page: int = 1,
    page_size: int = 10,
    sort: str = "latest",
    min_messages_gt: int | None = None,
    intent: str | None = None,
    activity: str | None = None,
    q: str = "",
):
    bucket_fmt, threshold, upper = _bucket_expr(range_, start, end)
    sess_date_sql = _date_bounds_sql(range_, start, end, "s.first_message_at")
    shop_filter = _normalize_shop_filter(shop)
    shop_sql, shop_params = _shop_where_sql(shop_filter, "s.shop")

    page = max(1, int(page or 1))
    page_size = min(100, max(1, int(page_size or 10)))
    sort_norm = str(sort or "latest").strip().lower()
    order_map = {
        "latest": "s.first_message_at DESC, s.id DESC",
        "oldest": "s.first_message_at ASC, s.id ASC",
        "most_msgs": "s.message_count DESC, s.first_message_at DESC",
        "most_tokens": "s.tokens_total DESC, s.first_message_at DESC",
        "longest": "s.duration_seconds DESC, s.first_message_at DESC",
    }
    order_sql = order_map.get(sort_norm, order_map["latest"])

    where_clauses = []
    params: list = []
    if bucket:
        where_clauses.append(sess_date_sql)
        where_clauses.append(f"DATE_FORMAT(s.first_message_at, '{bucket_fmt}') = %s")
        params.append(bucket)
    else:
        where_clauses.append(sess_date_sql)

    if shop_sql:
        # _shop_where_sql starts with " AND ..."
        where_clauses.append(shop_sql.lstrip()[4:])
        params.extend(shop_params)

    if min_messages_gt is not None and min_messages_gt > 0:
        where_clauses.append("COALESCE(s.message_count, 0) > %s")
        params.append(int(min_messages_gt))

    intent_norm = str(intent or "").strip().lower()
    if intent_norm and intent_norm != "all":
        if intent_norm == "fallback":
            known_non_fallback = (
                "product_search",
                "compatibility",
                "troubleshooting",
                "generic_product",
                "order_inquiry",
                "support_request",
                "howto",
            )
            placeholders = ", ".join(["%s"] * len(known_non_fallback))
            where_clauses.append(
                f"(LOWER(COALESCE(s.first_intent, '')) = 'fallback'"
                f" OR COALESCE(s.first_intent, '') = ''"
                f" OR LOWER(COALESCE(s.first_intent, '')) NOT IN ({placeholders}))"
            )
            params.extend(known_non_fallback)
        else:
            where_clauses.append(
                "(LOWER(COALESCE(s.first_intent, '')) = %s"
                " OR EXISTS (SELECT 1 FROM messages mi"
                " WHERE mi.session_id = s.id AND LOWER(COALESCE(mi.intent, '')) = %s))"
            )
            params.extend([intent_norm, intent_norm])

    act_norm = str(activity or "").strip().lower()
    if act_norm == "add_to_cart":
        where_clauses.append(
            "EXISTS (SELECT 1 FROM product_events pe WHERE pe.session_id = s.id AND pe.event_type = 'add_to_cart')"
        )
    elif act_norm == "view_details":
        where_clauses.append(
            "EXISTS (SELECT 1 FROM product_events pe WHERE pe.session_id = s.id AND pe.event_type = 'view_details')"
        )
    elif act_norm == "any_click":
        where_clauses.append(
            "EXISTS (SELECT 1 FROM product_events pe WHERE pe.session_id = s.id AND pe.event_type IN ('add_to_cart', 'view_details'))"
        )
    elif act_norm == "rated":
        where_clauses.append(
            "EXISTS (SELECT 1 FROM chat_ratings cr WHERE cr.session_id = s.id)"
        )
    elif act_norm == "has_label_scan":
        where_clauses.append(
            "EXISTS (SELECT 1 FROM ai_calls ac WHERE ac.session_id = s.id AND ac.call_type = 'label_scan')"
        )

    q_clean = str(q or "").strip()
    if q_clean:
        like_val = f"%{q_clean}%"
        where_clauses.append(
            "(s.id LIKE %s OR LOWER(COALESCE(s.shop, '')) LIKE LOWER(%s)"
            " OR LOWER(COALESCE(s.first_intent, '')) LIKE LOWER(%s)"
            " OR EXISTS (SELECT 1 FROM messages mq WHERE mq.session_id = s.id"
            " AND (mq.user_message LIKE %s OR mq.ai_message LIKE %s OR CAST(mq.entities AS CHAR) LIKE %s)))"
        )
        params.extend([like_val, like_val, like_val, like_val, like_val, like_val])

    where_sql = " AND ".join(where_clauses)

    with get_db() as (conn, cursor):
        cursor.execute(
            f"SELECT COUNT(*) AS total FROM sessions s WHERE {where_sql}",
            tuple(params),
        )
        total = int((cursor.fetchone() or {}).get("total") or 0)
        total_pages = max(1, (total + page_size - 1) // page_size)
        if page > total_pages:
            page = total_pages
        offset = (page - 1) * page_size

        cursor.execute(
            f"""SELECT s.*, cr.rating AS chat_rating
                FROM sessions s
                LEFT JOIN chat_ratings cr ON cr.session_id = s.id
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT %s OFFSET %s""",
            (*params, page_size, offset),
        )
        sess_rows = cursor.fetchall() or []

        if not sess_rows:
            return {
                "sessions": [],
                "total": total,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
            }

        sess_ids = [s["id"] for s in sess_rows]
        id_placeholders = ", ".join(["%s"] * len(sess_ids))

        cursor.execute(
            f"""SELECT id, session_id, created_at, user_message, ai_message,
                       intent, stage, suggestions, products, tokens_input, tokens_output
                FROM messages WHERE session_id IN ({id_placeholders}) ORDER BY id""",
            tuple(sess_ids),
        )
        msgs_by_sess: dict[str, list] = {}
        for m in cursor.fetchall() or []:
            msgs_by_sess.setdefault(m["session_id"], []).append(m)

        cursor.execute(
            f"SELECT DISTINCT session_id, model FROM ai_calls WHERE session_id IN ({id_placeholders})",
            tuple(sess_ids),
        )
        models_by_sess: dict[str, list] = {}
        for r in cursor.fetchall() or []:
            if r.get("model"):
                models_by_sess.setdefault(r["session_id"], []).append(r["model"])

        cursor.execute(
            f"""SELECT session_id, product_id, event_type, created_at
                FROM product_events
                WHERE session_id IN ({id_placeholders})
                ORDER BY id""",
            tuple(sess_ids),
        )
        events_by_sess: dict[str, list] = {}
        for ev in cursor.fetchall() or []:
            events_by_sess.setdefault(ev["session_id"], []).append(ev)

        raw = []
        for s in sess_rows:
            sid = s["id"]
            msgs = msgs_by_sess.get(sid, [])
            model_rows = models_by_sess.get(sid, [])
            ev_rows = events_by_sess.get(sid, [])
            s_shop = (s.get("shop") or "").strip().lower()
            shop_label, shop_color = _shop_meta(s_shop or "_unassigned")

            raw.append(
                {
                    "session_id": sid,
                    "shop": s_shop,
                    "shop_label": shop_label if s_shop else "Unassigned",
                    "shop_color": shop_color,
                    "first_message_at": _dt_str(s["first_message_at"]),
                    "last_message_at": _dt_str(s["last_message_at"]),
                    "message_count": s["message_count"],
                    "first_intent": s["first_intent"],
                    "tokens_total": s["tokens_total"] or 0,
                    "duration_seconds": s["duration_seconds"] or 0,
                    "rating": s.get("chat_rating"),
                    "model_names": model_rows,
                    "events": [
                        {
                            "product_id": ev["product_id"],
                            "event_type": ev["event_type"],
                            "created_at": _dt_str(ev["created_at"]),
                        }
                        for ev in ev_rows
                    ],
                    "messages": [
                        {
                            "id": m["id"],
                            "created_at": _dt_str(m["created_at"]),
                            "user_message": m["user_message"],
                            "ai_message": m["ai_message"],
                            "intent": m["intent"],
                            "stage": m["stage"],
                            "suggestions": json.loads(m["suggestions"] or "[]"),
                            "products": json.loads(m["products"] or "[]"),
                            "tokens_input": m["tokens_input"],
                            "tokens_output": m["tokens_output"],
                        }
                        for m in msgs
                    ],
                }
            )

    return {
        "sessions": raw,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def get_ai_calls_for_session(session_id: str):
    with get_db() as (conn, cursor):
        cursor.execute(
            """SELECT message_id, call_type, model,
                      tokens_input, tokens_output, tokens_total
               FROM ai_calls
               WHERE session_id = %s
               ORDER BY id""",
            (session_id,),
        )
        rows = cursor.fetchall()

    grouped = {}
    for r in rows:
        grouped.setdefault(r["message_id"], []).append(r)

    return grouped


def backfill_ai_call_message_id(session_id: str, message_id: int):
    with get_db() as (conn, cursor):
        cursor.execute(
            """UPDATE ai_calls
               SET message_id = %s
               WHERE session_id = %s AND message_id IS NULL""",
            (message_id, session_id),
        )

def update_ai_message(message_id: int, ai_message: str):
    if not message_id:
        return
    with get_db() as (conn, cursor):
        cursor.execute(
            "UPDATE messages SET ai_message = %s WHERE id = %s",
            (ai_message, message_id),
        )


def save_chat_rating(session_id: str, rating: int, message_id=None):
    ensure_session(session_id)
    now = _now()
    with get_db() as (conn, cursor):
        cursor.execute(
            """INSERT INTO chat_ratings
               (session_id, message_id, rating, created_at, updated_at)
               VALUES (%s,%s,%s,%s,%s)
               ON DUPLICATE KEY UPDATE
                 rating = VALUES(rating),
                 message_id = VALUES(message_id),
                 updated_at = VALUES(updated_at)""",
            (session_id, message_id, rating, now, now),
        )


def _parse_label_scan_row(raw_response: str) -> dict:
    """Parse stored ai_calls.response for call_type='label_scan' into structured fields + status."""
    raw = str(raw_response or "").strip()
    if not raw:
        return {
            "status": "failed",
            "error_kind": "empty",
            "brand": "",
            "model_number": "",
            "appliance_type": "",
            "error": "Empty AI response",
        }

    cleaned = raw
    if cleaned.startswith("```"):
        parts = cleaned.split("```")
        if len(parts) >= 2:
            cleaned = parts[1]
            if cleaned.startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.strip()

    try:
        parsed = json.loads(cleaned)
    except Exception:
        return {
            "status": "failed",
            "error_kind": "empty",
            "brand": "",
            "model_number": "",
            "appliance_type": "",
            "error": "Invalid AI JSON response",
        }

    if not isinstance(parsed, dict):
        return {
            "status": "failed",
            "error_kind": "empty",
            "brand": "",
            "model_number": "",
            "appliance_type": "",
            "error": "Unexpected response format",
        }

    err = str(parsed.get("error") or "").strip()
    if err:
        ek = (
            "limit"
            if re.search(r"429|quota|rate.?limit|credit|billing|insufficient", err, re.I)
            else "api"
        )
        return {
            "status": "failed",
            "error_kind": ek,
            "brand": "",
            "model_number": "",
            "appliance_type": "",
            "error": err,
        }

    brand = str(parsed.get("brand") or "").strip()
    app_type = str(parsed.get("appliance_type") or "").strip()
    raw_model = str(parsed.get("model_number") or "").strip()
    model_number = (
        re.sub(
            r"^(MODEL|MOD|MODEL NO|MODEL NUMBER|MOD NO)[\s.:#-]*",
            "",
            raw_model,
            flags=re.IGNORECASE,
        )
        .strip()
        .upper()
    )

    ek = ""
    if model_number:
        status = "found"
    elif brand or app_type:
        status = "partial"
    else:
        status = "failed"
        ek = "empty"
        err = "No details extracted from label"

    return {
        "status": status,
        "error_kind": ek,
        "brand": brand,
        "model_number": model_number,
        "appliance_type": app_type,
        "error": err,
    }


def get_label_scan_analytics(
    range_: str,
    start=None,
    end=None,
    shop: str | None = None,
    *,
    page: int = 1,
    page_size: int = 10,
    sort: str = "latest",
    status: str = "all",
    source: str = "all",
    brand: str = "all",
    appliance: str = "all",
    q: str = "",
) -> dict:
    """Return paginated scan rows, KPI totals, and filter facets from ai_calls (call_type='label_scan')."""
    _, threshold, upper = _bucket_expr(range_, start, end)
    shop_filter = _normalize_shop_filter(shop)
    if not shop_filter:
        shop_sql, shop_params = "", ()
    elif shop_filter == "_unassigned":
        shop_sql = (
            " AND COALESCE(NULLIF(s.shop, ''), '') = ''"
            " AND COALESCE(NULLIF(ac.site, ''), '') = ''"
        )
        shop_params = ()
    else:
        store_dom = (
            ((Config.SHOPIFY_STORES.get(shop_filter) or {}).get("store") or "")
            .strip()
            .lower()
        )
        if store_dom and store_dom != shop_filter:
            shop_sql = (
                " AND (LOWER(COALESCE(s.shop, '')) = %s"
                " OR LOWER(COALESCE(ac.site, '')) IN (%s, %s))"
            )
            shop_params = (shop_filter, shop_filter, store_dom)
        else:
            shop_sql = (
                " AND (LOWER(COALESCE(s.shop, '')) = %s"
                " OR LOWER(COALESCE(ac.site, '')) = %s)"
            )
            shop_params = (shop_filter, shop_filter)

    page = max(1, int(page or 1))
    page_size = min(100, max(1, int(page_size or 10)))
    sort_norm = str(sort or "latest").strip().lower()
    order_sql = (
        "ac.created_at ASC, ac.id ASC"
        if sort_norm in ("oldest", "first")
        else "ac.created_at DESC, ac.id DESC"
    )
    status_norm = str(status or "all").strip().lower()
    source_norm = str(source or "all").strip().lower()
    brand_norm = str(brand or "all").strip().lower()
    app_norm = str(appliance or "all").strip().lower()
    q_norm = str(q or "").strip().lower()
    ac_date_sql = _date_bounds_sql(range_, start, end, "ac.created_at")

    with get_db() as (conn, cursor):
        cursor.execute(
            f"""SELECT ac.id, ac.session_id, ac.created_at, ac.response,
                       ac.source, ac.site, s.shop AS shop
                FROM ai_calls ac
                LEFT JOIN sessions s ON s.id = ac.session_id
                WHERE ac.call_type = 'label_scan'
                  AND {ac_date_sql}
                  {shop_sql}
                ORDER BY {order_sql}""",
            shop_params,
        )
        rows = cursor.fetchall() or []

    sessions_seen = set()
    found_cnt = 0
    partial_cnt = 0
    failed_cnt = 0
    empty_cnt = 0
    limit_cnt = 0
    api_cnt = 0

    brands_seen: dict[str, str] = {}
    appliances_seen: dict[str, str] = {}
    sites_seen: set[str] = set()
    sources_seen: set[str] = set()
    filtered_scans = []

    for r in rows:
        sid = str(r.get("session_id") or "").strip()
        if sid:
            sessions_seen.add(sid)
        parsed = _parse_label_scan_row(r.get("response") or "")
        st = parsed["status"]
        ek = parsed["error_kind"]
        if st == "found":
            found_cnt += 1
        elif st == "partial":
            partial_cnt += 1
        else:
            failed_cnt += 1
            if ek == "limit":
                limit_cnt += 1
            elif ek == "api":
                api_cnt += 1
            else:
                empty_cnt += 1

        sk = (r.get("shop") or "").strip().lower()
        site_val = str(r.get("site") or "").strip()
        if not site_val and sk:
            cfg = Config.SHOPIFY_STORES.get(sk) or {}
            site_val = (cfg.get("store") or "").strip() or sk
        if site_val:
            sites_seen.add(site_val)

        raw_src = str(r.get("source") or "").strip().lower()
        if raw_src in ("chatbot", "partfinder"):
            src_val = "chatbot"
        elif raw_src in ("label_scanner", "scanner", "label-scanner"):
            src_val = "label_scanner"
        else:
            src_val = "unknown"
        sources_seen.add(src_val)

        b_val = parsed["brand"]
        a_val = parsed["appliance_type"]
        if b_val:
            brands_seen.setdefault(b_val.lower(), b_val)
        if a_val:
            appliances_seen.setdefault(a_val.lower(), a_val)

        # Apply row-level server filters
        if status_norm == "found" and st != "found":
            continue
        if status_norm == "partial" and st != "partial":
            continue
        if status_norm == "unreadable" and not (st == "failed" and ek == "empty"):
            continue
        if status_norm == "error" and not (st == "failed" and ek in ("limit", "api")):
            continue
        if status_norm == "limit" and not (st == "failed" and ek == "limit"):
            continue

        if source_norm and source_norm != "all" and src_val != source_norm:
            continue
        if brand_norm and brand_norm != "all" and b_val.lower() != brand_norm:
            continue
        if app_norm and app_norm != "all" and a_val.lower() != app_norm:
            continue
        if q_norm:
            hay = " ".join(
                [
                    b_val,
                    parsed["model_number"],
                    a_val,
                    parsed["error"],
                    site_val,
                    src_val,
                    sk,
                    sid,
                ]
            ).lower()
            if q_norm not in hay:
                continue

        filtered_scans.append(
            {
                "id": r.get("id"),
                "session_id": sid,
                "source": src_val,
                "site": site_val,
                "shop": sk or "_unassigned",
                "status": st,
                "error_kind": ek,
                "brand": b_val,
                "model_number": parsed["model_number"],
                "appliance_type": a_val,
                "error": parsed["error"],
                "created_at": _dt_str(r.get("created_at")),
            }
        )

    total_filtered = len(filtered_scans)
    total_pages = max(1, (total_filtered + page_size - 1) // page_size)
    if page > total_pages:
        page = total_pages
    offset = (page - 1) * page_size
    paged_scans = filtered_scans[offset : offset + page_size]

    return {
        "total_scans": len(rows),
        "unique_sessions": len(sessions_seen),
        "model_found_count": found_cnt,
        "partial_count": partial_cnt,
        "failed_count": failed_cnt,
        "unreadable_count": empty_cnt,
        "limit_error_count": limit_cnt,
        "api_error_count": api_cnt,
        "filtered_total": total_filtered,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "facets": {
            "brands": sorted(brands_seen.values(), key=str.lower),
            "appliances": sorted(appliances_seen.values(), key=str.lower),
            "sources": sorted(sources_seen),
            "sites": sorted(sites_seen, key=str.lower),
        },
        "scans": paged_scans,
    }