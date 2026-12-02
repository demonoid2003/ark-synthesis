"""PostgreSQL storage for the test storefront. Never log the connection URL."""
import os
from pathlib import Path
from threading import Lock

import psycopg
from psycopg.rows import dict_row

_schema_ready = False
_schema_lock = Lock()
SCHEMA = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")

def connect():
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("Database is not configured")
    return psycopg.connect(url, connect_timeout=5,
                           options="-c statement_timeout=5000 -c lock_timeout=3000")

def ensure_schema():
    global _schema_ready
    with _schema_lock:
        if _schema_ready:
            return
        with connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(183024611)")
            conn.execute(SCHEMA, prepare=False)
        _schema_ready = True

def check_database():
    ensure_schema()
    with connect() as conn:
        return conn.execute("SELECT 1").fetchone()[0] == 1

def record_user(steam_id):
    ensure_schema()
    with connect() as conn:
        conn.execute(
            """INSERT INTO shop_users (steam_id) VALUES (%s)
               ON CONFLICT (steam_id) DO UPDATE SET last_seen_at = now()""",
            (steam_id,),
        )

def user_orders(steam_id):
    ensure_schema()
    with connect() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT o.order_id, o.total_kopecks, o.currency, o.is_test,
                          o.payment_status, o.delivery_status, o.created_at, s.display_name AS server_name
                   FROM shop_orders o LEFT JOIN game_servers s ON s.server_id = o.server_id
                   WHERE o.steam_id = %s
                   ORDER BY o.created_at DESC, o.order_id DESC LIMIT 50""",
                (steam_id,),
            )
            return cur.fetchall()


def list_servers():
    ensure_schema()
    with connect() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT server_id, display_name FROM game_servers WHERE enabled AND server_id = %s", ("omega_server21",))
            return cur.fetchall()

def create_test_order(steam_id, checkout_key, items):
    """Store a draft and its item price snapshot atomically. No fulfillment."""
    ensure_schema()
    total = sum(item["quantity"] * item["unit_price_kopecks"] for item in items)
    with connect() as conn:
        conn.execute(
            "INSERT INTO shop_users (steam_id) VALUES (%s) ON CONFLICT (steam_id) DO UPDATE SET last_seen_at = now()",
            (steam_id,),
        )
        row = conn.execute(
            """INSERT INTO shop_orders
                 (steam_id, server_id, total_kopecks, is_test, payment_status, delivery_status, checkout_key)
               SELECT %s, server_id, %s, true, 'draft', 'not_started', %s
               FROM game_servers WHERE server_id = 'omega_server21' AND enabled
               ON CONFLICT (checkout_key) DO NOTHING RETURNING order_id""",
            (steam_id, total, checkout_key),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT order_id FROM shop_orders WHERE checkout_key = %s AND steam_id = %s",
                (checkout_key, steam_id),
            ).fetchone()
            if row is None:
                raise RuntimeError("Test server unavailable")
            return row[0]
        order_id = row[0]
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO shop_order_items
                   (order_id, product_id, product_name, quantity, unit_price_kopecks)
                   VALUES (%s, %s, %s, %s, %s)""",
                [(order_id, item["product_id"], item["name"], item["quantity"],
                  item["unit_price_kopecks"]) for item in items],
            )
        return order_id

def admin_orders(before=None):
    """Read-only test order overview; called only after server-side admin authorization."""
    ensure_schema()
    with connect() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT o.order_id, o.steam_id, o.total_kopecks, o.is_test,
                          o.payment_status, o.delivery_status, o.created_at, s.display_name AS server_name
                   FROM shop_orders o LEFT JOIN game_servers s ON s.server_id = o.server_id
                   WHERE o.is_test AND (%s::bigint IS NULL OR o.order_id < %s::bigint)
                   ORDER BY o.order_id DESC LIMIT 51""",
                (before, before),
            )
            orders = cur.fetchall()
            more = len(orders) > 50
            orders = orders[:50]
            if orders:
                cur.execute(
                    """SELECT order_id, product_id, product_name, quantity, unit_price_kopecks
                       FROM shop_order_items WHERE order_id = ANY(%s::bigint[])
                       ORDER BY order_id, product_id""",
                    ([o["order_id"] for o in orders],),
                )
                grouped = {}
                for item in cur.fetchall():
                    grouped.setdefault(item["order_id"], []).append(item)
                for order in orders:
                    order["items"] = grouped.get(order["order_id"], [])
            cur.execute("SELECT count(*) AS users FROM shop_users")
            users = cur.fetchone()["users"]
            cur.execute("SELECT count(*) AS orders FROM shop_orders WHERE is_test")
            count = cur.fetchone()["orders"]
            return orders, more, users, count


def queue_rcon_test(order_id, steam_id):
    ensure_schema()
    with connect() as conn:
        return conn.execute(
            """INSERT INTO rcon_test_jobs (order_id, steam_id)
               SELECT order_id, steam_id FROM shop_orders
               WHERE order_id = %s AND steam_id = %s AND is_test
                 AND server_id = 'omega_server21' AND payment_status = 'draft'
                 AND delivery_status = 'not_started'
               ON CONFLICT (order_id) DO NOTHING RETURNING order_id""",
            (order_id, steam_id),
        ).fetchone() is not None

def claim_rcon_test(allowed):
    ensure_schema()
    with connect() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """UPDATE rcon_test_jobs SET state = 'claimed', claimed_at = now()
                   WHERE order_id = (SELECT order_id FROM rcon_test_jobs
                    WHERE state = 'queued' AND steam_id = ANY(%s::text[])
                    ORDER BY order_id LIMIT 1 FOR UPDATE SKIP LOCKED)
                   RETURNING order_id, steam_id""", (allowed,))
            return cur.fetchone()

def report_rcon_test(order_id, result):
    ensure_schema()
    with connect() as conn:
        return conn.execute(
            """UPDATE rcon_test_jobs SET state = 'review', result = %s, finished_at = now()
               WHERE order_id = %s AND state = 'claimed' RETURNING order_id""",
            (result, order_id),
        ).fetchone() is not None

def verify_rcon_test(order_id, steam_id):
    ensure_schema()
    with connect() as conn:
        return conn.execute(
            """UPDATE rcon_test_jobs SET state = 'verified', finished_at = now()
               WHERE order_id = %s AND steam_id = %s AND state IN ('claimed','review')
               RETURNING order_id""", (order_id, steam_id),
        ).fetchone() is not None

def rcon_test_states():
    ensure_schema()
    with connect() as conn:
        return dict(conn.execute("SELECT order_id, state FROM rcon_test_jobs ORDER BY order_id DESC LIMIT 500").fetchall())
