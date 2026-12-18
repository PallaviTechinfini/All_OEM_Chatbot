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
    with get_db() as (conn, cursor):

        cursor.execute(
            """
        CREATE TABLE IF NOT EXISTS sessions (
            id VARCHAR(255) PRIMARY KEY,
            first_message_at DATETIME,
            last_message_at DATETIME,
            message_count INT DEFAULT 0,
            first_intent VARCHAR(100),
            tokens_total INT DEFAULT 0,
            duration_seconds INT DEFAULT 0
        )
        """
        )

        cursor.execute(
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
        """
        )

        cursor.execute(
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
        """
        )

        cursor.execute(
            """
        CREATE TABLE IF NOT EXISTS ai_calls (
            id INT AUTO_INCREMENT PRIMARY KEY,
            session_id VARCHAR(255),
            message_id INT,
            created_at DATETIME,
            call_type VARCHAR(100),
            model VARCHAR(100),
            prompt TEXT,
            response TEXT,
            tokens_input INT,
            tokens_output INT,
            tokens_total INT
        )
        """
        )

        cursor.execute(
            """
        CREATE TABLE IF NOT EXISTS product_events (
            id INT AUTO_INCREMENT PRIMARY KEY,
            session_id VARCHAR(255),
            message_id INT,
            product_id VARCHAR(255),
            event_type VARCHAR(50),
            created_at DATETIME
        )
        """
        )
        cursor.execute(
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
        """
        )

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


def _product_url(p):
    """Store page for a saved product card (same URL rule as partfinder.html)."""
    handle = (p.get("handle") or "").strip()
    if handle:
        return f"https://genuinereplacementparts.com/products/{handle}"
    u = (p.get("search_url") or "").strip()
    return u if u.lower().startswith(("http://", "https://")) else None


def _build_product_lookup(msg_rows):
    """Map product_id / sku / handle -> display details, from messages.products JSON.
    msg_rows are newest-first, so the first hit for a key is the latest version."""
    lookup = {}
    for r in msg_rows:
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
                "url": _product_url(p),
            }
            for key in (p.get("product_id"), p.get("sku"), p.get("handle")):
                if key:
                    lookup.setdefault(str(key).strip().lower(), details)
    return lookup


def _product_details(lookup, pid):
    return lookup.get(str(pid or "").strip().lower())


def ensure_session(session_id: str):
    with get_db() as (conn, cursor):
        cursor.execute(
            """INSERT IGNORE INTO sessions (id, first_message_at, last_message_at)
               VALUES (%s, %s, %s)""",
            (session_id, _now(), _now()),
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
):
    ensure_session(session_id)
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
               first_intent = COALESCE(first_intent, %s)
               WHERE id = %s""",
            (now, tokens_input + tokens_output, now, intent, session_id),
        )

    return message_id


# ---------------------------------------------------------------------------
# Save Products
# ---------------------------------------------------------------------------
def save_products(session_id, message_id, algolia_products, ai_suggestions):
    now = _now()
    rows = []

    for p in algolia_products:
        rows.append(
            (
                session_id,
                message_id,
                now,
                "algolia",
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
):
    tokens_total = tokens_input + tokens_output

    with get_db() as (conn, cursor):
        cursor.execute(
            """INSERT INTO ai_calls
               (session_id, message_id, created_at, call_type, model,
                prompt, response, tokens_input, tokens_output, tokens_total)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                session_id,
                message_id,
                _now(),
                call_type,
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
def save_product_event(session_id, message_id, product_id, event_type):
    with get_db() as (conn, cursor):
        cursor.execute(
            """INSERT INTO product_events
               (session_id, message_id, product_id, event_type, created_at)
               VALUES (%s,%s,%s,%s,%s)""",
            (session_id, message_id, product_id, event_type, _now()),
        )


# ---------------------------------------------------------------------------
# Get Cart Events
# ---------------------------------------------------------------------------
def get_cart_events(range_, start=None, end=None):
    _, threshold, upper = _bucket_expr(range_, start, end)

    with get_db() as (conn, cursor):
        cursor.execute(
            f"""SELECT product_id, session_id, created_at
                FROM product_events
                WHERE event_type = 'add_to_cart'
                  AND DATE(created_at) >= {threshold}
                  AND DATE(created_at) <= {upper}
                ORDER BY created_at DESC"""
        )
        rows = cursor.fetchall()

        cursor.execute(
            f"""SELECT products FROM messages
                WHERE products IS NOT NULL AND products <> '[]'
                  AND DATE(created_at) >= DATE_SUB({threshold}, INTERVAL 1 DAY)
                  AND DATE(created_at) <= {upper}
                ORDER BY id DESC
                LIMIT 5000"""
        )
        lookup = _build_product_lookup(cursor.fetchall())

    product_map = {}
    session_set = set()

    for row in rows:
        pid = row["product_id"] or "unknown"
        if pid not in product_map:
            product_map[pid] = {"count": 0, "last_added": None}

        product_map[pid]["count"] += 1

        if product_map[pid]["last_added"] is None:
            product_map[pid]["last_added"] = _dt_str(row["created_at"])

        if row["session_id"]:
            session_set.add(row["session_id"])

    by_product = sorted(
        [
            {"product_id": k, **v, "details": _product_details(lookup, k)}
            for k, v in product_map.items()
        ],
        key=lambda x: x["count"],
        reverse=True,
    )

    return {
        "status": "success",
        "total_events": len(rows),
        "unique_products": len(product_map),
        "unique_sessions": len(session_set),
        "by_product": by_product,
    }


# ---------------------------------------------------------------------------
# Get Click Events ("View details" clicks) - same shape as get_cart_events
# ---------------------------------------------------------------------------
def get_click_events(range_, start=None, end=None):
    _, threshold, upper = _bucket_expr(range_, start, end)

    with get_db() as (conn, cursor):
        cursor.execute(
            f"""SELECT product_id, session_id, created_at
                FROM product_events
                WHERE event_type = 'view_details'
                  AND DATE(created_at) >= {threshold}
                  AND DATE(created_at) <= {upper}
                ORDER BY created_at DESC"""
        )
        rows = cursor.fetchall()

        # product details (title, image, sku...) saved with the chat messages
        cursor.execute(
            f"""SELECT products FROM messages
                WHERE products IS NOT NULL AND products <> '[]'
                  AND DATE(created_at) >= DATE_SUB({threshold}, INTERVAL 1 DAY)
                  AND DATE(created_at) <= {upper}
                ORDER BY id DESC
                LIMIT 5000"""
        )
        lookup = _build_product_lookup(cursor.fetchall())

    product_map = {}
    session_set = set()

    for row in rows:
        pid = row["product_id"] or "unknown"
        if pid not in product_map:
            product_map[pid] = {"count": 0, "last_clicked": None}

        product_map[pid]["count"] += 1

        if product_map[pid]["last_clicked"] is None:
            product_map[pid]["last_clicked"] = _dt_str(row["created_at"])

        if row["session_id"]:
            session_set.add(row["session_id"])

    by_product = sorted(
        [
            {"product_id": k, **v, "details": _product_details(lookup, k)}
            for k, v in product_map.items()
        ],
        key=lambda x: x["count"],
        reverse=True,
    )

    return {
        "status": "success",
        "total_events": len(rows),
        "unique_products": len(product_map),
        "unique_sessions": len(session_set),
        "by_product": by_product,
    }


def _map_intent(intent):
    allowed = {"product_search", "troubleshooting", "fallback"}
    i = (intent or "").strip().lower()
    return i if i in allowed else "fallback"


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


def get_overview(range_: str, start=None, end=None) -> dict:
    from datetime import datetime, timedelta

    bucket_fmt, threshold, upper = _bucket_expr(range_, start, end)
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
                WHERE DATE(first_message_at) >= {threshold}
                  AND DATE(first_message_at) <= {upper}
                  AND first_intent IS NOT NULL
                GROUP BY first_intent"""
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
                WHERE DATE(first_message_at) >= {threshold}
                  AND DATE(first_message_at) <= {upper}
                  AND first_intent IS NOT NULL
                GROUP BY bucket, first_intent
                ORDER BY bucket"""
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
                WHERE DATE(first_message_at) >= {threshold}
                  AND DATE(first_message_at) <= {upper}
                GROUP BY bucket
                ORDER BY bucket"""
        )
        sess_rows = cursor.fetchall()

        sess_labels = [r["bucket"] for r in sess_rows]
        sess_counts = [r["cnt"] for r in sess_rows]

    return {
        "status": "success",
        "scenario_counts": scenario_counts,
        "intent_timeseries": {"labels": labels, "series": series},
        "session_timeseries": {"labels": sess_labels, "counts": sess_counts},
    }


def get_sessions_for_bucket(range_: str, bucket: str, start=None, end=None):
    bucket_fmt, threshold, upper = _bucket_expr(range_, start, end)

    with get_db() as (conn, cursor):

        if bucket:
            cursor.execute(
                f"""SELECT * FROM sessions
                    WHERE DATE_FORMAT(first_message_at, '{bucket_fmt}') = %s
                    ORDER BY first_message_at DESC""",
                (bucket,),
            )
        else:
            cursor.execute(
                f"""SELECT * FROM sessions
                    WHERE DATE(first_message_at) >= {threshold}
                      AND DATE(first_message_at) <= {upper}
                    ORDER BY first_message_at DESC"""
            )

        sess_rows = cursor.fetchall()

        raw = []
        for s in sess_rows:

            cursor.execute(
                """SELECT * FROM messages
                   WHERE session_id = %s ORDER BY id""",
                (s["id"],),
            )
            msgs = cursor.fetchall()

            cursor.execute(
                "SELECT DISTINCT model FROM ai_calls WHERE session_id = %s", (s["id"],)
            )
            model_rows = cursor.fetchall()

            raw.append(
                {
                    "session_id": s["id"],
                    "first_message_at": _dt_str(s["first_message_at"]),
                    "last_message_at": _dt_str(s["last_message_at"]),
                    "message_count": s["message_count"],
                    "first_intent": s["first_intent"],
                    "tokens_total": s["tokens_total"] or 0,
                    "duration_seconds": s["duration_seconds"] or 0,
                    "model_names": [r["model"] for r in model_rows],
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

    return raw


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