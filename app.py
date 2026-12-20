"""
DukaanSaathi AI - Har Dukaan Ka Digital Dimagh
Chat-first business and inventory assistant for small Pakistani shopkeepers.
Record sales, expenses, udhaar (credit) and stock in English, Urdu or Roman Urdu.

Run locally:  streamlit run app.py
"""
import calendar
import base64
import copy
import difflib
import hashlib
import io
import ipaddress
import json
import math
import os
import random
import re
import sqlite3
import secrets
from contextlib import closing
from datetime import date, datetime, timedelta
from html import escape
from typing import List, Literal, Optional, TypedDict
from urllib.parse import quote, urlsplit

import pandas as pd
import plotly.express as px
import streamlit as st
from pydantic import BaseModel, Field, ValidationError
from streamlit.errors import StreamlitSecretNotFoundError

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

try:
    from groq import Groq
except ImportError:  # the app still works with the built-in rule-based parser
    Groq = None

try:
    from langgraph.graph import END, StateGraph
except ImportError:  # the app falls back to a plain Python router
    StateGraph = None

try:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
except ImportError:
    colors = A4 = landscape = getSampleStyleSheet = SimpleDocTemplate = Paragraph = Spacer = Table = TableStyle = None

try:
    from rapidfuzz import fuzz

    def ratio(a, b):
        return fuzz.ratio(a, b)
except ImportError:  # slower but dependency-free fuzzy matching
    def ratio(a, b):
        return difflib.SequenceMatcher(None, a, b).ratio() * 100

DB_PATH = os.getenv("DUKAAN_DB", "dukaansaathi.db")
APP_DIR = os.path.dirname(os.path.abspath(__file__))
APP_ICON_PATH = os.path.join(APP_DIR, "dukaansaathi_app_icon_1024.png")
LOGO_HORIZONTAL_PATH = os.path.join(APP_DIR, "dukaansaathi_logo_horizontal.png")
LOGO_DARK_PATH = os.path.join(APP_DIR, "dukaansaathi_logo_transparent.png")
LOGO_LIGHT_PATH = os.path.join(APP_DIR, "dukaansaathi_logo_transparent_light.png")
AUTH_DB_PATH = os.getenv(
    "DUKAAN_AUTH_DB",
    os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "dukaansaathi_auth.db"),
)
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")

SCHEMA = """
CREATE TABLE IF NOT EXISTS products(
    product_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    aliases TEXT DEFAULT '',
    category TEXT DEFAULT 'General',
    unit TEXT DEFAULT 'pcs',
    stock_qty REAL DEFAULT 0,
    min_stock REAL DEFAULT 0,
    cost_price REAL DEFAULT 0,
    sale_price REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS customers(
    customer_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    phone TEXT DEFAULT '',
    credit_limit REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sales(
    sale_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_date TEXT NOT NULL,
    total_amount REAL NOT NULL,
    payment_type TEXT NOT NULL,
    customer_id INTEGER REFERENCES customers(customer_id),
    status TEXT DEFAULT 'confirmed'
);
CREATE TABLE IF NOT EXISTS sale_items(
    sale_item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id INTEGER NOT NULL REFERENCES sales(sale_id),
    product_id INTEGER NOT NULL REFERENCES products(product_id),
    quantity REAL NOT NULL,
    unit_price REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS expenses(
    expense_id INTEGER PRIMARY KEY AUTOINCREMENT,
    expense_date TEXT NOT NULL,
    category TEXT DEFAULT 'Other',
    amount REAL NOT NULL,
    note TEXT DEFAULT '',
    status TEXT DEFAULT 'confirmed'
);
CREATE TABLE IF NOT EXISTS credit_transactions(
    transaction_id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL REFERENCES customers(customer_id),
    type TEXT NOT NULL CHECK(type IN ('udhaar','payment')),
    amount REAL NOT NULL,
    txn_date TEXT NOT NULL,
    note TEXT DEFAULT '',
    status TEXT DEFAULT 'confirmed',
    due_date TEXT,
    applies_to INTEGER,
    archived INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS audit_logs(
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    raw_input TEXT DEFAULT '',
    agent_used TEXT DEFAULT '',
    action_taken TEXT NOT NULL,
    reference_id INTEGER,
    action_type TEXT NOT NULL,
    payload TEXT DEFAULT '{}',
    undone INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS shop_metadata(
    metadata_key TEXT PRIMARY KEY,
    metadata_value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS staff(
    staff_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    phone TEXT DEFAULT '',
    role TEXT DEFAULT '',
    salary REAL DEFAULT 0,
    status TEXT DEFAULT 'active'
);
CREATE TABLE IF NOT EXISTS staff_attendance(
    attendance_id INTEGER PRIMARY KEY AUTOINCREMENT,
    staff_id INTEGER NOT NULL REFERENCES staff(staff_id),
    attendance_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('present','absent','leave','half-day')),
    note TEXT DEFAULT '',
    UNIQUE(staff_id, attendance_date)
);
CREATE TABLE IF NOT EXISTS staff_payments(
    payment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    staff_id INTEGER NOT NULL REFERENCES staff(staff_id),
    payment_type TEXT NOT NULL CHECK(payment_type IN ('salary','advance')),
    amount REAL NOT NULL,
    payment_date TEXT NOT NULL,
    salary_month TEXT DEFAULT '',
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS suppliers(
    supplier_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    phone TEXT DEFAULT '',
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS supplier_transactions(
    transaction_id INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier_id INTEGER NOT NULL REFERENCES suppliers(supplier_id),
    type TEXT NOT NULL CHECK (type IN ('purchase','payment')),
    amount REAL NOT NULL,
    txn_date TEXT NOT NULL,
    note TEXT DEFAULT '',
    status TEXT DEFAULT 'confirmed'
);
CREATE TABLE IF NOT EXISTS invoices(
    invoice_id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_date TEXT NOT NULL,
    customer_id INTEGER REFERENCES customers(customer_id),
    customer_name TEXT NOT NULL,
    subtotal REAL NOT NULL,
    discount REAL DEFAULT 0,
    total REAL NOT NULL,
    paid REAL DEFAULT 0,
    note TEXT DEFAULT '',
    status TEXT DEFAULT 'confirmed'
);
CREATE TABLE IF NOT EXISTS invoice_items(
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER NOT NULL REFERENCES invoices(invoice_id),
    product_name TEXT NOT NULL,
    quantity REAL NOT NULL,
    unit_price REAL NOT NULL,
    line_total REAL NOT NULL
);
"""
POSTGRES_SCHEMA = re.sub(
    r"\bINTEGER\b",
    "BIGINT",
    SCHEMA.replace(
        "INTEGER PRIMARY KEY AUTOINCREMENT",
        "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY",
    ),
)
AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS shops(
    shop_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    enabled_features TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shopkeepers(
    shopkeeper_id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(shop_id),
    name TEXT NOT NULL,
    username TEXT UNIQUE NOT NULL,
    password_salt TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""
MIGRATIONS = [  # columns added after the first release, so older databases keep working
    ("sales", "status", "TEXT DEFAULT 'confirmed'"),
    ("expenses", "status", "TEXT DEFAULT 'confirmed'"),
    ("credit_transactions", "status", "TEXT DEFAULT 'confirmed'"),
    ("credit_transactions", "due_date", "TEXT"),
    ("credit_transactions", "applies_to", "INTEGER"),
    ("credit_transactions", "archived", "INTEGER DEFAULT 0"),
]
DEFAULT_CREDIT_DAYS = 15
RESET_TABLES = (
    "invoice_items", "invoices", "supplier_transactions", "suppliers",
    "staff_attendance", "staff_payments", "staff", "audit_logs", "credit_transactions",
    "sale_items", "sales", "expenses", "customers", "products",
)
BUSINESS_TABLES = ("products", "customers", "sales", "sale_items", "expenses", "credit_transactions", "audit_logs",
                   "staff", "staff_attendance", "staff_payments", "suppliers", "supplier_transactions",
                   "invoices", "invoice_items")
BUSINESS_ID_COLUMNS = {
    "products": "product_id",
    "customers": "customer_id",
    "sales": "sale_id",
    "sale_items": "sale_item_id",
    "expenses": "expense_id",
    "credit_transactions": "transaction_id",
    "audit_logs": "log_id",
    "staff": "staff_id",
    "staff_attendance": "attendance_id",
    "staff_payments": "payment_id",
    "suppliers": "supplier_id",
    "supplier_transactions": "transaction_id",
    "invoices": "invoice_id",
    "invoice_items": "item_id",
}
EXPENSE_CATEGORIES = ["Shop supplies", "Transport", "Utility bill", "Rent", "Salary", "Other"]


# --------------------------------------------------------------------------
# Database helpers
# --------------------------------------------------------------------------
def connect():
    database_url = auth_database_url()
    shop_id = active_shop_id()
    if database_url:
        if psycopg is None:
            raise RuntimeError("DATABASE_URL requires psycopg; install the requirements.txt dependencies.")
        if shop_id is None:
            raise RuntimeError("A shop account is required before connecting to shop storage.")
        conn = None
        try:
            conn = psycopg.connect(database_url, row_factory=hybrid_row)
            conn.execute(f'SET search_path TO "shop_{int(shop_id)}"')
            return PostgresConnection(conn)
        except psycopg.Error as error:
            if conn is not None:
                conn.close()
            raise ShopDatabaseUnavailable from error
    conn = sqlite3.connect(active_database_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def active_shop_id():
    account = st.session_state.get("auth")
    return int(account["shop_id"]) if account is not None else None


def active_database_path():
    shop_id = active_shop_id()
    return shop_database_path(shop_id) if shop_id is not None else DB_PATH


class DatabaseRow(dict):
    def __init__(self, columns, values):
        super().__init__(zip(columns, values))
        self._values = values

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


def hybrid_row(cursor):
    if cursor.description is None:
        return tuple
    columns = [column.name for column in cursor.description]
    return lambda values: DatabaseRow(columns, values)


class PostgresConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement, args=()):
        try:
            return self.connection.execute(statement.replace("?", "%s"), args)
        except psycopg.Error as error:
            raise ShopDatabaseUnavailable from error

    def executemany(self, statement, rows):
        cursor = self.connection.cursor()
        try:
            cursor.executemany(statement.replace("?", "%s"), rows)
        except psycopg.Error as error:
            raise ShopDatabaseUnavailable from error
        return cursor

    def commit(self):
        try:
            self.connection.commit()
        except psycopg.Error as error:
            raise ShopDatabaseUnavailable from error

    def rollback(self):
        try:
            self.connection.rollback()
        except psycopg.Error as error:
            raise ShopDatabaseUnavailable from error

    def close(self):
        self.connection.close()


def query(sql, args=()):
    with closing(connect()) as conn:
        return conn.execute(sql, args).fetchall()


def insert_id(conn, statement, args, id_column):
    row = conn.execute(f"{statement} RETURNING {id_column}", args).fetchone()
    return row[0]


def query_df(sql, args=()):
    with closing(connect()) as conn:
        cursor = conn.execute(sql, args)
        columns = [column.name if hasattr(column, "name") else column[0] for column in cursor.description]
        rows = cursor.fetchall()
        return pd.DataFrame([[row[column] for column in columns] for row in rows], columns=columns)


def migrate_sqlite_customer_names(conn):
    for index in conn.execute("PRAGMA index_list(customers)").fetchall():
        if not index["unique"]:
            continue
        index_name = index["name"].replace('"', '""')
        columns = [
            row["name"] for row in conn.execute(f'PRAGMA index_info("{index_name}")').fetchall()
        ]
        if columns != ["name"]:
            continue
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "CREATE TABLE customers_new("
                "customer_id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "name TEXT NOT NULL, phone TEXT DEFAULT '', credit_limit REAL DEFAULT 0)"
            )
            conn.execute(
                "INSERT INTO customers_new(customer_id,name,phone,credit_limit) "
                "SELECT customer_id,name,phone,credit_limit FROM customers"
            )
            conn.execute("DROP TABLE customers")
            conn.execute("ALTER TABLE customers_new RENAME TO customers")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")
        break


def init_db():
    database_url = auth_database_url()
    if database_url:
        if psycopg is None:
            raise RuntimeError("DATABASE_URL requires psycopg; install the requirements.txt dependencies.")
        shop_id = active_shop_id()
        if shop_id is None:
            raise RuntimeError("A shop account is required before initializing shop storage.")
        schema_name = f"shop_{int(shop_id)}"
        try:
            with psycopg.connect(database_url, row_factory=hybrid_row) as conn:
                conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema_name}"')
                conn.execute(f'SET search_path TO "{schema_name}"')
                for statement in POSTGRES_SCHEMA.split(";"):
                    if statement.strip():
                        conn.execute(statement)
                for table, col, definition in MIGRATIONS:
                    exists = conn.execute(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_schema=current_schema() AND table_name=%s AND column_name=%s",
                        (table, col),
                    ).fetchone()
                    if not exists:
                        pg_definition = re.sub(r"\bINTEGER\b", "BIGINT", definition)
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {pg_definition}")
                conn.execute("ALTER TABLE customers DROP CONSTRAINT IF EXISTS customers_name_key")
                migrate_legacy_shop_database(conn, schema_name)
        except psycopg.Error as error:
            raise ShopDatabaseUnavailable from error
        except (OSError, sqlite3.Error) as error:
            raise ShopDatabaseMigrationError from error
        return
    with closing(connect()) as conn:
        conn.executescript(SCHEMA)
        for table, col, definition in MIGRATIONS:
            cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
        conn.commit()
        migrate_sqlite_customer_names(conn)
        conn.commit()


def migrate_legacy_shop_database(conn, schema_name):
    migrated = conn.execute(
        "SELECT metadata_value FROM shop_metadata WHERE metadata_key='legacy_sqlite_migrated'"
    ).fetchone()
    if migrated:
        return

    legacy_path = legacy_shop_database_path(st.session_state.get("auth"))
    if legacy_path and os.path.isfile(legacy_path):
        with closing(sqlite3.connect(legacy_path)) as legacy:
            legacy_tables = {
                row[0] for row in legacy.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for table in BUSINESS_TABLES:
                if table not in legacy_tables:
                    continue
                source_cursor = legacy.execute(f"SELECT * FROM {table}")
                source_columns = [column[0] for column in source_cursor.description]
                target_columns = {
                    row[0] for row in conn.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema=current_schema() AND table_name=%s",
                        (table,),
                    ).fetchall()
                }
                columns = [column for column in source_columns if column in target_columns]
                if not columns:
                    continue
                rows = legacy.execute(
                    f"SELECT {', '.join(columns)} FROM {table}"
                ).fetchall()
                if not rows:
                    continue
                placeholders = ", ".join(["%s"] * len(columns))
                column_sql = ", ".join(columns)
                with conn.cursor() as cursor:
                    cursor.executemany(
                        f"INSERT INTO {table} ({column_sql}) VALUES ({placeholders}) ON CONFLICT DO NOTHING",
                        rows,
                    )
                id_column = BUSINESS_ID_COLUMNS[table]
                if id_column in columns:
                    max_id = conn.execute(f"SELECT MAX({id_column}) FROM {table}").fetchone()[0]
                    if max_id is not None:
                        sequence = conn.execute(
                            "SELECT pg_get_serial_sequence(%s, %s)",
                            (f"{schema_name}.{table}", id_column),
                        ).fetchone()[0]
                        if sequence:
                            conn.execute("SELECT setval(%s, %s, true)", (sequence, max_id))

    conn.execute(
        "INSERT INTO shop_metadata(metadata_key,metadata_value) "
        "VALUES('legacy_sqlite_migrated','1') ON CONFLICT(metadata_key) DO NOTHING"
    )


class AuthDatabaseUnavailable(Exception):
    """The configured persistent authentication database could not be reached."""


class ShopDatabaseUnavailable(Exception):
    """The configured persistent shop database could not be reached."""


class ShopDatabaseMigrationError(Exception):
    """Existing local shop records could not be migrated to PostgreSQL."""


class InvalidAuthDatabaseUrl(Exception):
    """The configured authentication database URI is malformed."""


def validate_auth_database_url(database_url):
    try:
        parsed = urlsplit(database_url)
        hostname = parsed.hostname
        parsed.port
    except ValueError as error:
        raise InvalidAuthDatabaseUrl from error

    if parsed.scheme not in ("postgres", "postgresql") or not hostname:
        raise InvalidAuthDatabaseUrl
    try:
        ipaddress.ip_address(hostname)
        return
    except ValueError:
        pass

    labels = hostname[:-1].split(".") if hostname.endswith(".") else hostname.split(".")
    if any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in labels):
        raise InvalidAuthDatabaseUrl


def init_auth_db():
    database_url = auth_database_url()
    if database_url:
        if psycopg is None:
            raise RuntimeError("DATABASE_URL requires psycopg; install the requirements.txt dependencies.")
        validate_auth_database_url(database_url)
        try:
            with psycopg.connect(database_url) as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS shops("
                    "shop_id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,"
                    "name TEXT NOT NULL, enabled_features TEXT DEFAULT '', created_at TEXT NOT NULL)"
                )
                conn.execute(
                    "ALTER TABLE shops ADD COLUMN IF NOT EXISTS enabled_features TEXT DEFAULT ''"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS shopkeepers("
                    "shopkeeper_id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,"
                    "shop_id BIGINT NOT NULL REFERENCES shops(shop_id),"
                    "name TEXT NOT NULL, username TEXT UNIQUE NOT NULL,"
                    "password_salt TEXT NOT NULL, password_hash TEXT NOT NULL, created_at TEXT NOT NULL)"
                )
        except (psycopg.Error, UnicodeError) as error:
            raise AuthDatabaseUnavailable from error
        return
    with closing(sqlite3.connect(AUTH_DB_PATH)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(AUTH_SCHEMA)
        shop_columns = {row[1] for row in conn.execute("PRAGMA table_info(shops)").fetchall()}
        if "enabled_features" not in shop_columns:
            conn.execute("ALTER TABLE shops ADD COLUMN enabled_features TEXT DEFAULT ''")
        conn.commit()


def auth_database_url():
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        return database_url
    try:
        return st.secrets.get("DATABASE_URL")
    except StreamlitSecretNotFoundError:
        return None


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    password_hash = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000
    ).hex()
    return salt, password_hash


def shop_database_path(shop_id):
    folder, filename = os.path.split(AUTH_DB_PATH)
    stem, extension = os.path.splitext(filename)
    name = f"{stem}_shop_{shop_id}{extension or '.db'}"
    return os.path.join(folder, name)


def legacy_shop_database_path(account):
    if not account or not os.path.isfile(AUTH_DB_PATH):
        return None
    with closing(sqlite3.connect(AUTH_DB_PATH)) as conn:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(shopkeepers)")
        }
        if not {"shop_id", "username"}.issubset(columns):
            return None
        row = conn.execute(
            "SELECT shop_id FROM shopkeepers WHERE username=?",
            (account["username"].strip().lower(),),
        ).fetchone()
    return shop_database_path(int(row[0])) if row else None


def register_shopkeeper(shop_name, full_name, username, password, enabled_features=None):
    username = username.strip().lower()
    if len(username) < 3:
        return False, "Username kam az kam 3 characters ka hona chahiye."
    if len(password) < 6:
        return False, "Password kam az kam 6 characters ka hona chahiye."
    if not shop_name.strip() or not full_name.strip():
        return False, "Shop aur aap ka naam darj karein."
    enabled_features = ",".join(sorted(set(enabled_features or [])))
    init_auth_db()
    salt, password_hash = hash_password(password)
    database_url = auth_database_url()
    if database_url:
        if psycopg is None:
            raise RuntimeError("DATABASE_URL requires psycopg; install the requirements.txt dependencies.")
        try:
            with psycopg.connect(database_url) as conn:
                shop = conn.execute(
                    "INSERT INTO shops(name,enabled_features,created_at) VALUES(%s,%s,%s) RETURNING shop_id",
                    (shop_name.strip(), enabled_features, datetime.now().isoformat(timespec="seconds")),
                ).fetchone()
                conn.execute(
                    "INSERT INTO shopkeepers(shop_id,name,username,password_salt,password_hash,created_at)"
                    " VALUES(%s,%s,%s,%s,%s,%s)",
                    (shop[0], full_name.strip(), username, salt, password_hash,
                     datetime.now().isoformat(timespec="seconds")),
                )
                return True, shop[0]
        except psycopg.errors.UniqueViolation:
            return False, "Yeh username pehle se use ho raha hai."

    with closing(sqlite3.connect(AUTH_DB_PATH)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            cur = conn.execute(
                "INSERT INTO shops(name,enabled_features,created_at) VALUES(?,?,?)",
                (shop_name.strip(), enabled_features, datetime.now().isoformat(timespec="seconds")),
            )
            conn.execute(
                "INSERT INTO shopkeepers(shop_id,name,username,password_salt,password_hash,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (cur.lastrowid, full_name.strip(), username, salt, password_hash,
                 datetime.now().isoformat(timespec="seconds")),
            )
            conn.commit()
            return True, cur.lastrowid
        except sqlite3.IntegrityError:
            conn.rollback()
            return False, "Yeh username pehle se use ho raha hai."


def authenticate_shopkeeper(username, password):
    init_auth_db()
    database_url = auth_database_url()
    if database_url:
        if psycopg is None:
            raise RuntimeError("DATABASE_URL requires psycopg; install the requirements.txt dependencies.")
        with psycopg.connect(database_url, row_factory=dict_row) as conn:
            row = conn.execute(
                "SELECT k.*, s.name AS shop_name, s.enabled_features FROM shopkeepers k "
                "JOIN shops s ON s.shop_id=k.shop_id WHERE k.username=%s",
                (username.strip().lower(),),
            ).fetchone()
        if not row:
            return None
        _, password_hash = hash_password(password, row["password_salt"])
        return dict(row) if secrets.compare_digest(password_hash, row["password_hash"]) else None

    with closing(sqlite3.connect(AUTH_DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT k.*, s.name AS shop_name, s.enabled_features FROM shopkeepers k "
            "JOIN shops s ON s.shop_id=k.shop_id WHERE k.username=?",
            (username.strip().lower(),),
        ).fetchone()
    if not row:
        return None
    _, password_hash = hash_password(password, row["password_salt"])
    return dict(row) if secrets.compare_digest(password_hash, row["password_hash"]) else None


def money(n):
    return f"Rs. {float(n):,.0f}"


def today():
    return date.today().isoformat()


def set_shop_metadata(conn, key, value):
    conn.execute(
        "INSERT INTO shop_metadata(metadata_key,metadata_value) VALUES(?,?) "
        "ON CONFLICT(metadata_key) DO UPDATE SET metadata_value=excluded.metadata_value",
        (key, value),
    )


def shop_has_records(conn):
    return any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in RESET_TABLES)


def seed_demo_data(force=False):
    """Load sample_shop.json once into a shop database without replacing existing records."""
    data_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_shop.json")
    with closing(connect()) as conn:
        if auth_database_url():
            conn.execute("SELECT pg_advisory_xact_lock(?)", (int(active_shop_id()),))
        else:
            conn.execute("BEGIN IMMEDIATE")
        status = conn.execute(
            "SELECT metadata_value FROM shop_metadata WHERE metadata_key='sample_data_status'"
        ).fetchone()
        if status and not force:
            return False
        if shop_has_records(conn):
            set_shop_metadata(conn, "sample_data_status", "existing")
            conn.commit()
            return False
        try:
            with open(data_path, "r", encoding="utf-8") as source:
                data = json.load(source)
        except (OSError, json.JSONDecodeError):
            conn.rollback()
            st.error("sample_shop.json file nahi mili ya valid nahi hai.")
            return False

        conn.executemany(
            "INSERT INTO products(name,aliases,category,unit,stock_qty,min_stock,cost_price,sale_price)"
            " VALUES(?,?,?,?,?,?,?,?)",
            [(p["name"], p["aliases"], p["category"], p["unit"], p["stock_qty"], p["min_stock"],
              p["cost_price"], p["sale_price"]) for p in data["products"]],
        )
        for customer in data["customers"]:
            customer_id = insert_id(
                conn, "INSERT INTO customers(name,phone) VALUES(?,?)",
                (customer["name"], customer.get("phone", "")),
                "customer_id",
            )
            taken = (date.today() - timedelta(days=customer["taken_days_ago"])).isoformat()
            due = (date.today() + timedelta(days=customer["due_days_from_today"])).isoformat()
            conn.execute("INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note,due_date) "
                         "VALUES(?,?,?,?,?,?)",
                         (customer_id, "udhaar", customer["udhaar_amount"], taken,
                          "Sample udhaar", due))
            if customer.get("paid_amount", 0):
                conn.execute("INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note) VALUES(?,?,?,?,?)",
                             (customer_id, "payment", customer["paid_amount"], today(), "Part payment"))
        prices = {
            r["name"]: (r["product_id"], r["sale_price"])
            for r in conn.execute("SELECT product_id,name,sale_price FROM products")
        }
        for sale in data["sales"]:
            d = (date.today() - timedelta(days=sale["days_ago"])).isoformat()
            lines = [(prices[name][0], qty, prices[name][1])
                     for name, qty in sale["items"].items() if name in prices]
            if lines:
                sale_id = insert_id(
                    conn, "INSERT INTO sales(sale_date,total_amount,payment_type) VALUES(?,?,?)",
                    (d, sum(qty * price for _, qty, price in lines), "cash"),
                    "sale_id",
                )
                conn.executemany("INSERT INTO sale_items(sale_id,product_id,quantity,unit_price) VALUES(?,?,?,?)",
                                 [(sale_id, pid, q, pr) for pid, q, pr in lines])
        for expense in data["expenses"]:
            d = (date.today() - timedelta(days=expense["days_ago"])).isoformat()
            conn.execute(
                "INSERT INTO expenses(expense_date,category,amount,note,status) VALUES(?,?,?,?,?)",
                (d, expense["category"], expense["amount"], expense.get("note", "Sample data"), "confirmed"),
            )
        set_shop_metadata(conn, "sample_data_status", "loaded")
        conn.commit()
    return True


def reset_database(load_sample=True):
    """Delete ALL records, then optionally reload the sample shop."""
    with closing(connect()) as conn:
        for table in RESET_TABLES:
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM shop_metadata WHERE metadata_key='sample_data_status'")
        conn.commit()
    if load_sample:
        return seed_demo_data(force=True)
    with closing(connect()) as conn:
        set_shop_metadata(conn, "sample_data_status", "empty")
        conn.commit()
    return False


def get_products():
    return query("SELECT * FROM products ORDER BY name")


def get_customers():
    return query("SELECT * FROM customers ORDER BY name")


def customer_label(customer):
    phone = (customer["phone"] or "").strip()
    contact = phone if phone else "no phone"
    return f"{customer['name']} — {contact} (#{customer['customer_id']})"


def product_by_id(pid):
    rows = query("SELECT * FROM products WHERE product_id=?", (pid,))
    return rows[0] if rows else None


def customer_by_id(cid):
    rows = query("SELECT * FROM customers WHERE customer_id=?", (cid,))
    return rows[0] if rows else None


def customer_balance(customer_id):
    return query(
        "SELECT COALESCE(SUM(CASE WHEN type='udhaar' THEN amount ELSE -amount END),0) AS b "
        "FROM credit_transactions WHERE customer_id=? AND status='confirmed'", (customer_id,))[0]["b"]


def balances_df():
    return query_df(
        'SELECT c.customer_id AS "ID", c.name AS "Customer", c.phone AS "Phone", '
        'COALESCE(SUM(CASE WHEN t.type=\'udhaar\' THEN t.amount ELSE -t.amount END),0) AS "Balance" '
        "FROM customers c LEFT JOIN credit_transactions t "
        'ON t.customer_id=c.customer_id AND t.status=\'confirmed\' GROUP BY c.customer_id ORDER BY "Balance" DESC')


def udhaar_entries():
    """One row per udhaar entry. Payments are matched to the entry they were made for;
    all other payments clear the oldest entries first."""
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT t.transaction_id AS id, t.customer_id, c.name, t.amount, t.txn_date, t.due_date, t.note, t.archived "
            "FROM credit_transactions t JOIN customers c ON c.customer_id=t.customer_id "
            "WHERE t.type='udhaar' AND t.status='confirmed' ORDER BY t.txn_date, t.transaction_id").fetchall()
        pays = conn.execute("SELECT customer_id, amount, applies_to FROM credit_transactions "
                            "WHERE type='payment' AND status='confirmed' ORDER BY transaction_id").fetchall()
    entries = {r["id"]: {**dict(r), "paid": 0.0} for r in rows}
    spare = {}
    for p in pays:
        e = entries.get(p["applies_to"]) if p["applies_to"] else None
        used = 0.0
        if e:
            used = min(p["amount"], e["amount"] - e["paid"])
            e["paid"] += used
        if p["amount"] - used > 0:
            spare[p["customer_id"]] = spare.get(p["customer_id"], 0.0) + p["amount"] - used
    for e in entries.values():
        take = min(spare.get(e["customer_id"], 0.0), e["amount"] - e["paid"])
        e["paid"] += take
        spare[e["customer_id"]] = spare.get(e["customer_id"], 0.0) - take
    for e in entries.values():
        e["remaining"] = max(e["amount"] - e["paid"], 0.0)
        if e["remaining"] <= 0.005:
            e["status"] = "Paid"
        elif e["due_date"] and e["due_date"] < today():
            e["status"] = "Overdue"
        elif e["paid"] > 0.005:
            e["status"] = "Partial"
        else:
            e["status"] = "Pending"
    return list(entries.values())


def day_total(table, date_col, amount_col, day):
    return query(f"SELECT COALESCE(SUM({amount_col}),0) AS t FROM {table} WHERE {date_col}=? AND status='confirmed'",
                 (day,))[0]["t"]


def avg_daily_sales(product_id, days=14):
    since = (date.today() - timedelta(days=days)).isoformat()
    row = query("SELECT COALESCE(SUM(si.quantity),0) AS q FROM sale_items si JOIN sales s ON s.sale_id=si.sale_id "
                "WHERE si.product_id=? AND s.sale_date>=? AND s.status='confirmed'", (product_id, since))[0]
    return row["q"] / days


def stock_status():
    """Per-product stock, minimum level, daily demand and estimated days left."""
    out = []
    for p in get_products():
        demand = avg_daily_sales(p["product_id"])
        days_left = p["stock_qty"] / demand if demand > 0 else None
        below = p["min_stock"] > 0 and p["stock_qty"] <= p["min_stock"]
        urgent = below or (days_left is not None and days_left <= 3)
        margin = (p["sale_price"] - p["cost_price"]) / p["sale_price"] * 100 if p["sale_price"] else 0
        out.append({"row": p, "demand": demand, "days_left": days_left, "urgent": urgent, "margin": margin})
    return out


# --------------------------------------------------------------------------
# Entity matching: products and customers (RapidFuzz + tap-to-clarify)
# --------------------------------------------------------------------------
STOP_TOKENS = {"pack", "packs", "packet", "packets", "pcs", "kg", "the", "and"}
COMMAND_WORDS = {"udhaar", "udhar", "diya", "diye", "sale", "becha", "bechi", "kharcha", "budget", "khareed",
                 "kharid", "stock", "kitna", "hain", "hai", "aaj", "list", "check", "low", "advice", "credit"}
UNIT_WORDS = r"(?:x|pcs|piece|pieces|kg|packet|packets|pack|packs|bori|dabba|dabbe)"


def alias_index():
    idx = {}
    for p in get_products():
        names = {p["name"].lower()} | {a.strip().lower() for a in (p["aliases"] or "").split(",") if a.strip()}
        names |= {t for t in re.findall(r"[a-z]+", p["name"].lower()) if len(t) >= 3 and t not in STOP_TOKENS}
        for n in names:
            idx.setdefault(n, set()).add(p["product_id"])
    return idx


def find_items(text):
    """Find products in free text. Each hit lists every product it could mean."""
    low = " " + re.sub(r"[^a-z0-9. ]", " ", text.lower()) + " "
    idx = alias_index()
    work, spans = low, []

    def claim(alias, start, end):
        nonlocal work
        spans.append((start, end, alias))
        work = work[:start] + " " * (end - start) + work[end:]

    for alias in sorted(idx, key=len, reverse=True):  # longest names first, so "cooking oil" beats "oil"
        m = re.search(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", work)
        while m:
            claim(alias, m.start(), m.end())
            m = re.search(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", work)
    for m in list(re.finditer(r"[a-z]{4,}", work)):  # spelling variants, e.g. "cheni"
        word = m.group(0)
        if word in COMMAND_WORDS:
            continue
        best = max(idx, key=lambda a: ratio(word, a))
        if ratio(word, best) >= 88:
            claim(best, m.start(), m.end())

    items = []
    for start, end, alias in sorted(spans):  # left to right, so each number is used once
        qty = 1.0
        q = re.search(rf"(\d+(?:\.\d+)?)\s*{UNIT_WORDS}?\s*$", low[:start])  # "3 oil", "2 kg sugar"
        if q:
            qty = float(q.group(1))
            low = low[:q.start()] + " " * (q.end() - q.start()) + low[q.end():]
        else:  # "sugar 2 kg": a number after the name counts if it has a unit or is small
            a = re.match(rf"\s*(\d+(?:\.\d+)?)\s*({UNIT_WORDS})?(?![a-z0-9])", low[end:])
            if a and (a.group(2) or float(a.group(1)) <= 100):
                qty = float(a.group(1))
                low = low[:end] + " " * a.end() + low[end + a.end():]
        cands = sorted(idx[alias])
        pid = cands[0] if len(cands) == 1 else None
        p = product_by_id(pid) if pid else None
        items.append({"product_id": pid, "name": p["name"] if p else None, "qty": qty,
                      "candidates": [] if pid else cands, "alias": alias})
    return items


def resolve_customer(text, hint=None):
    """Return {'status': ok|ambiguous|new|none, 'ids': [...], 'name': str}."""
    customers, low = get_customers(), text.lower()
    full = [c for c in customers if re.search(rf"(?<![a-z]){re.escape(c['name'].lower())}(?![a-z])", low)]
    if full:
        best = max(len(c["name"]) for c in full)
        full = [c for c in full if len(c["name"]) == best]
        if len(full) == 1:
            return {"status": "ok", "ids": [full[0]["customer_id"]], "name": full[0]["name"]}
    words = re.findall(r"[a-z]+", (hint or "").lower())
    if not words:
        m = re.search(r"\b([a-z]{2,20})\s+(?:ko|ne)\b", low)
        words = [m.group(1)] if m else []
    if words:
        def fits(c):
            toks = re.findall(r"[a-z]+", c["name"].lower())
            return all(any(ratio(w, t) >= 85 for t in toks) for w in words)
        matches = [c for c in customers if fits(c)]
        if len(matches) == 1:
            return {"status": "ok", "ids": [matches[0]["customer_id"]], "name": matches[0]["name"]}
        if len(matches) > 1:
            return {"status": "ambiguous", "ids": [c["customer_id"] for c in matches], "name": " ".join(words).title()}
        return {"status": "new", "ids": [], "name": " ".join(words).title()}
    seen = set(re.findall(r"[a-z]+", low))
    matches = [c for c in customers if any(t in seen for t in re.findall(r"[a-z]{3,}", c["name"].lower()))]
    if len(matches) == 1:
        return {"status": "ok", "ids": [matches[0]["customer_id"]], "name": matches[0]["name"]}
    if len(matches) > 1:
        return {"status": "ambiguous", "ids": [c["customer_id"] for c in matches], "name": ""}
    return {"status": "none", "ids": [], "name": ""}


# --------------------------------------------------------------------------
# Language understanding: Groq + Pydantic schema first, rule-based fallback
# --------------------------------------------------------------------------
class LLMItem(BaseModel):
    product: str
    qty: float = 1


class LLMIntent(BaseModel):
    intent: Literal["sale", "expense", "payment", "balance", "low_stock", "stock_query", "restock_advice",
                    "summary", "udhaar_list", "sales_today", "sales_analysis", "other"]
    customer: Optional[str] = None
    items: List[LLMItem] = Field(default_factory=list)
    amount: Optional[float] = None
    payment: Optional[Literal["cash", "udhaar"]] = None
    budget: Optional[float] = None
    category: Optional[str] = None
    confidence: float = 0.8


def new_intent(kind="other", **kw):
    d = {"intent": kind, "customer_id": None, "customer_candidates": [], "customer_new": None, "items": [],
         "amount": None, "payment": None, "budget": None, "category": None, "source": "rules", "confidence": 0.7}
    d.update(kw)
    return d


def attach_customer(d, res):
    if res["status"] == "ok":
        d["customer_id"] = res["ids"][0]
    elif res["status"] == "ambiguous":
        d["customer_candidates"] = res["ids"]
    elif res["status"] == "new":
        d["customer_new"] = res["name"]
    return d


def get_api_key():
    key = os.getenv("GROQ_API_KEY")
    if key:
        return key
    try:
        return st.secrets["GROQ_API_KEY"]
    except Exception:
        return None


def llm_client():
    key = get_api_key()
    return Groq(api_key=key) if (Groq and key) else None


def llm_parse(text):
    client = llm_client()
    if not client:
        return None
    system = (
        "You read messages from a Pakistani shopkeeper (English, Urdu or Roman Urdu) and return ONLY JSON with keys: "
        'intent ("sale","expense","payment","balance","low_stock","stock_query","restock_advice","summary",'
        '"udhaar_list","sales_today","sales_analysis" or "other"), customer (string or null), items (list of {"product": string, '
        '"qty": number}), amount (number or null), payment ("cash","udhaar" or null), budget (number or null), '
        "category (string or null), confidence (0 to 1). A customer taking goods on credit is a sale with "
        "payment=udhaar. A customer paying back money is intent payment. Never calculate totals. "
        "Known products: " + ", ".join(p["name"] for p in get_products()))
    try:
        resp = client.chat.completions.create(
            model=GROQ_MODEL, temperature=0, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": system}, {"role": "user", "content": text}])
        res = LLMIntent.model_validate(json.loads(resp.choices[0].message.content))
    except (ValidationError, ValueError, Exception):
        return None
    if res.confidence < 0.5:
        return None
    d = new_intent(res.intent, amount=res.amount, payment=res.payment, budget=res.budget,
                   category=res.category, source="groq", confidence=res.confidence)
    for it in res.items:
        for hit in find_items(it.product):
            hit["qty"] = it.qty
            d["items"].append(hit)
    if res.customer:
        attach_customer(d, resolve_customer(res.customer, hint=res.customer))
    return d


def rule_parse(text):
    low = text.lower()
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", low) if re.search(r"\d", n)]
    items = find_items(text)
    cust = resolve_customer(text)
    d = new_intent(items=items)
    has_cust = cust["status"] in ("ok", "ambiguous")

    if re.search(
        r"suggestion|recommend|best.?sell|top.?sell|popular|kya add|kya rakh|kya stock|kya mangwa|"
        r"what should i|what to stock|which product|sale.*zyada|zyada.*(sale|bik)|sab se zyada.*(sale|bik)",
        low,
    ):
        d["intent"] = "sales_analysis"
    elif re.search(r"khareed|kharid|budget|restock|kya lun|kya len|kya khareed", low) and nums:
        d.update(intent="restock_advice", budget=nums[0])
    elif re.search(r"subah|morning|hisaab|hisab|summary|daily report", low):
        d["intent"] = "summary"
    elif re.search(r"udhaar list|credit list|khata list|sab ka udhaar|all udhaar", low) or low.strip() == "khata":
        d["intent"] = "udhaar_list"
    elif items and re.search(r"stock|kitna|how many|available|quantity|kitne", low) and not re.search(r"udhaar|udhar", low):
        d["intent"] = "stock_query"
    elif re.search(r"low stock|stock check|khatam|shortage|kam ho", low):
        d["intent"] = "low_stock"
    elif re.search(r"udhaar|udhar|credit", low) and (items or nums) and not re.search(r"kitna|balance|baqi|baaki", low):
        attach_customer(d, cust)
        d.update(intent="sale", payment="udhaar", amount=None if items else nums[0])
    elif re.search(r"kitna|balance|baqi|baaki|kitne", low) and has_cust:
        attach_customer(d, cust)
        d["intent"] = "balance"
    elif re.search(r"diye|diya|dia|ada|wapis|wapas|jama|payment|paid|repay", low) and nums and cust["status"] != "none":
        attach_customer(d, cust)
        d.update(intent="payment", amount=nums[0])
    elif re.search(r"kharcha|expense|bill|kiraya|rent|bijli|salary|tankhwah|transport|petrol", low) and nums:
        cat = ("Transport" if re.search(r"transport|petrol|delivery", low) else
               "Utility bill" if re.search(r"bijli|electric|bill", low) else
               "Rent" if re.search(r"rent|kiraya", low) else
               "Salary" if re.search(r"salary|tankhwah", low) else "Other")
        d.update(intent="expense", amount=nums[0], category=cat)
    elif not nums and re.search(r"(aaj|today).*(sale|bikri)|bikri|total sale|sales? kitni", low):
        d["intent"] = "sales_today"
    elif re.search(r"sale|bech|bik|sold", low) and (items or nums):
        d.update(intent="sale", payment="cash", amount=None if items else nums[0])
    return d


def parse_intent(text):
    return llm_parse(text) or rule_parse(text)


# --------------------------------------------------------------------------
# Audit log, actions and undo (the only code that writes business records)
# --------------------------------------------------------------------------
def audit(conn, raw, agents, desc, ref, kind, payload):
    conn.execute(
        "INSERT INTO audit_logs(timestamp,raw_input,agent_used,action_taken,reference_id,action_type,payload) "
        "VALUES(?,?,?,?,?,?,?)",
        (datetime.now().isoformat(timespec="seconds"), raw, ", ".join(agents or []), desc, ref, kind, json.dumps(payload)))


def execute_action(action, raw="", agents=None):
    with closing(connect()) as conn:
        kind = action["type"]
        if kind == "sale":
            cust_id = action.get("customer_id")
            if not cust_id and action.get("customer_new"):
                cust_id = insert_id(
                    conn,
                    "INSERT INTO customers(name,phone) VALUES(?,?)",
                    (action["customer_new"], action.get("customer_phone", "")),
                    "customer_id",
                )
            sale_id = insert_id(
                conn, "INSERT INTO sales(sale_date,total_amount,payment_type,customer_id) VALUES(?,?,?,?)",
                (today(), action["total"], action["payment"], cust_id), "sale_id",
            )
            credit_id, lines = None, []
            for it in action["items"]:
                conn.execute("INSERT INTO sale_items(sale_id,product_id,quantity,unit_price) VALUES(?,?,?,?)",
                             (sale_id, it["product_id"], it["qty"], it["price"]))
                conn.execute(
                    "UPDATE products SET stock_qty=CASE WHEN stock_qty-? < 0 THEN 0 "
                    "ELSE stock_qty-? END WHERE product_id=?",
                    (it["qty"], it["qty"], it["product_id"]),
                )
                lines.append([it["product_id"], it["qty"]])
            if action["payment"] == "udhaar":
                credit_id = insert_id(
                    conn,
                    "INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note,due_date) "
                    "VALUES(?,?,?,?,?,?)",
                    (cust_id, "udhaar", action["total"], today(), f"Sale #{sale_id}", action.get("due_date")),
                    "transaction_id",
                )
            audit(conn, raw, agents, action["summary"], sale_id, "sale",
                  {"sale_id": sale_id, "credit_id": credit_id, "items": lines})
        elif kind == "expense":
            eid = insert_id(
                conn, "INSERT INTO expenses(expense_date,category,amount,note) VALUES(?,?,?,?)",
                (today(), action["category"], action["amount"], action.get("note", raw)), "expense_id",
            )
            audit(conn, raw, agents, action["summary"], eid, "expense", {"expense_id": eid})
        elif kind == "payment":
            tid = insert_id(
                conn,
                "INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note,applies_to) VALUES(?,?,?,?,?,?)",
                (action["customer_id"], "payment", action["amount"], today(), "Payment received",
                 action.get("applies_to")),
                "transaction_id",
            )
            audit(conn, raw, agents, action["summary"], tid, "payment", {"txn_id": tid})
        elif kind == "udhaar_add":
            cust_id = action.get("customer_id")
            if not cust_id:
                cust_id = insert_id(
                    conn,
                    "INSERT INTO customers(name,phone) VALUES(?,?)",
                    (action["customer_new"], action.get("customer_phone", "")),
                    "customer_id",
                )
            tid = insert_id(
                conn,
                "INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note,due_date) VALUES(?,?,?,?,?,?)",
                (cust_id, "udhaar", action["amount"], action["txn_date"], action.get("note", ""),
                 action.get("due_date")),
                "transaction_id",
            )
            audit(conn, raw, agents, action["summary"], tid, "udhaar_add", {"txn_id": tid})
        elif kind == "udhaar_archive":
            conn.executemany("UPDATE credit_transactions SET archived=1 WHERE transaction_id=?",
                             [(i,) for i in action["ids"]])
            audit(conn, raw, agents, action["summary"], action["ids"][0], "udhaar_archive", {"ids": action["ids"]})
        elif kind == "udhaar_remove":
            conn.execute("UPDATE credit_transactions SET status='removed' WHERE transaction_id=?", (action["txn_id"],))
            audit(conn, raw, agents, action["summary"], action["txn_id"], "udhaar_remove", {"txn_id": action["txn_id"]})
        elif kind == "udhaar_due":
            conn.execute("UPDATE credit_transactions SET due_date=? WHERE transaction_id=?",
                         (action["new_due"], action["txn_id"]))
            audit(conn, raw, agents, action["summary"], action["txn_id"], "udhaar_due",
                  {"txn_id": action["txn_id"], "old": action.get("old_due")})
        elif kind == "stock_add":
            conn.execute("UPDATE products SET stock_qty=stock_qty+? WHERE product_id=?",
                         (action["qty"], action["product_id"]))
            audit(conn, raw, agents, action["summary"], action["product_id"], "stock_add",
                  {"product_id": action["product_id"], "qty": action["qty"]})
        conn.commit()
    return "Record save ho gaya."


def last_undoable():
    rows = query("SELECT * FROM audit_logs WHERE undone=0 AND action_type IN ('sale','expense','payment','stock_add',"
                 "'udhaar_add','udhaar_archive','udhaar_remove','udhaar_due') "
                 "ORDER BY log_id DESC LIMIT 1")
    return rows[0] if rows else None


def undo_latest():
    row = last_undoable()
    if not row:
        return "Undo karne ke liye koi record nahi."
    pl = json.loads(row["payload"])
    with closing(connect()) as conn:
        kind = row["action_type"]
        if kind == "sale":
            conn.execute("UPDATE sales SET status='reverted' WHERE sale_id=?", (pl["sale_id"],))
            if pl.get("credit_id"):
                conn.execute("UPDATE credit_transactions SET status='reverted' WHERE transaction_id=?", (pl["credit_id"],))
            for pid, qty in pl["items"]:
                conn.execute("UPDATE products SET stock_qty=stock_qty+? WHERE product_id=?", (qty, pid))
        elif kind == "expense":
            conn.execute("UPDATE expenses SET status='reverted' WHERE expense_id=?", (pl["expense_id"],))
        elif kind == "payment":
            conn.execute("UPDATE credit_transactions SET status='reverted' WHERE transaction_id=?", (pl["txn_id"],))
        elif kind == "stock_add":
            conn.execute(
                "UPDATE products SET stock_qty=CASE WHEN stock_qty-? < 0 THEN 0 "
                "ELSE stock_qty-? END WHERE product_id=?",
                (pl["qty"], pl["qty"], pl["product_id"]),
            )
        elif kind == "udhaar_add":
            conn.execute("UPDATE credit_transactions SET status='reverted' WHERE transaction_id=?", (pl["txn_id"],))
        elif kind == "udhaar_archive":
            conn.executemany("UPDATE credit_transactions SET archived=0 WHERE transaction_id=?", [(i,) for i in pl["ids"]])
        elif kind == "udhaar_remove":
            conn.execute("UPDATE credit_transactions SET status='confirmed' WHERE transaction_id=?", (pl["txn_id"],))
        elif kind == "udhaar_due":
            conn.execute("UPDATE credit_transactions SET due_date=? WHERE transaction_id=?", (pl["old"], pl["txn_id"]))
        conn.execute("UPDATE audit_logs SET undone=1 WHERE log_id=?", (row["log_id"],))
        audit(conn, "undo", ["Business Manager"], "Reverted: " + row["action_taken"], row["log_id"], "undo", {})
        conn.commit()
    return "Undo ho gaya: " + row["action_taken"]


# --------------------------------------------------------------------------
# The three agents. Each returns {"reply", "action", optional "clarify"}.
# All numbers come from the database, never from the language model.
# --------------------------------------------------------------------------
def clarify_product(intent, idx):
    it = intent["items"][idx]
    opts = []
    for pid in it["candidates"]:
        p = product_by_id(pid)
        opts.append({"label": f"{p['name']} ({money(p['sale_price'])})", "value": pid})
    return {"reply": f"'{it['alias']}' se kaun sa product muraad hai? Neeche se chunein.", "action": None,
            "clarify": {"slot": f"item:{idx}", "options": opts}}


def clarify_customer(intent):
    opts = []
    for cid in intent["customer_candidates"]:
        c = customer_by_id(cid)
        opts.append({"label": f"{customer_label(c)} (udhaar {money(customer_balance(cid))})", "value": cid})
    return {"reply": "Kaun sa customer? Neeche se chunein.", "action": None,
            "clarify": {"slot": "customer", "options": opts}}


def apply_choice(intent, slot, value):
    intent = copy.deepcopy(intent)
    if slot == "customer":
        intent["customer_id"], intent["customer_candidates"] = value, []
    else:
        it = intent["items"][int(slot.split(":")[1])]
        it["product_id"], it["candidates"], it["name"] = value, [], product_by_id(value)["name"]
    return intent


def customer_name(intent):
    if intent["customer_id"]:
        return customer_by_id(intent["customer_id"])["name"]
    return intent.get("customer_new")


def business_manager(intent):
    kind = intent["intent"]
    if kind == "udhaar_list":
        open_ = [e for e in udhaar_entries() if not e["archived"] and e["remaining"] > 0.005]
        if not open_:
            return {"reply": "Koi udhaar baqi nahi.", "action": None}
        open_.sort(key=lambda e: e["due_date"] or "9999")
        rows = [f"- {e['name']}: {money(e['remaining'])}, wapsi {e['due_date'] or 'tay nahi'} ({e['status']})" for e in open_]
        total = sum(e["remaining"] for e in open_)
        return {"reply": "Udhaar Khata (unpaid):\n" + "\n".join(rows) + f"\nKul baqi: {money(total)}", "action": None}
    if kind == "sales_today":
        return {"reply": f"Aaj ki confirmed sale: {money(day_total('sales', 'sale_date', 'total_amount', today()))}.",
                "action": None}
    if kind == "sale":
        for i, it in enumerate(intent["items"]):
            if it["product_id"] is None:
                return clarify_product(intent, i)
        pay = intent.get("payment") or "cash"
        if pay == "udhaar":
            if intent["customer_candidates"]:
                return clarify_customer(intent)
            if not (intent["customer_id"] or intent["customer_new"]):
                return {"reply": "Kis customer ko udhaar diya? Naam likhein, jaise: Ali ko 3 oil udhaar diya.", "action": None}
        lines, total = [], 0.0
        for it in intent["items"]:
            p = product_by_id(it["product_id"])
            if it["qty"] > p["stock_qty"]:
                return {"reply": f"{p['name']} ka stock sirf {p['stock_qty']:g} {p['unit']} hai, "
                                 f"{it['qty']:g} nahi becha ja sakta. Koi change nahi hua.", "action": None}
            lines.append({"product_id": p["product_id"], "name": p["name"], "qty": it["qty"], "price": p["sale_price"]})
            total += it["qty"] * p["sale_price"]
        if not lines:
            if not intent.get("amount"):
                return {"reply": "Kitne ki sale hui? Raqam ya cheez likhein.", "action": None}
            total = float(intent["amount"])
        cust = customer_name(intent) if pay == "udhaar" else None
        what = ", ".join(f"{l['qty']:g} x {l['name']}" for l in lines) or "total sale"
        new = " (naya customer)" if pay == "udhaar" and not intent["customer_id"] else ""
        due = (date.today() + timedelta(days=DEFAULT_CREDIT_DAYS)).isoformat() if pay == "udhaar" else None
        tail = f" - {cust}{new} ke khate mein udhaar, wapsi {due}" if pay == "udhaar" else " - cash"
        summary = f"{'Credit' if pay == 'udhaar' else 'Cash'} sale: {what} = {money(total)}" + (f" ({cust})" if cust else "")
        action = {"type": "sale", "items": lines, "total": total, "payment": pay, "summary": summary,
                  "customer_id": intent["customer_id"], "customer_new": intent["customer_new"], "due_date": due}
        return {"reply": f"Sale preview: {what} = {money(total)}{tail}.", "action": action}
    if kind == "expense":
        amt = float(intent.get("amount") or 0)
        if amt <= 0:
            return {"reply": "Kharcha kitna hua? Raqam likhein, jaise: 1500 ka expense transport.", "action": None}
        cat = intent.get("category") or "Other"
        return {"reply": f"Expense preview: {cat} {money(amt)}.",
                "action": {"type": "expense", "amount": amt, "category": cat, "summary": f"Expense {cat}: {money(amt)}"}}
    if kind in ("payment", "balance"):
        if intent["customer_candidates"]:
            return clarify_customer(intent)
        if not intent["customer_id"]:
            return {"reply": "Is naam ka customer nahi mila.", "action": None}
        cust = customer_by_id(intent["customer_id"])
        bal = customer_balance(cust["customer_id"])
        if kind == "balance":
            return {"reply": f"{cust['name']} ka udhaar {money(bal)} hai.", "action": None}
        if bal <= 0:
            return {"reply": f"{cust['name']} ka koi udhaar baqi nahi.", "action": None}
        amt = min(float(intent.get("amount") or 0), bal)
        if amt <= 0:
            return {"reply": f"Kitni payment mili? {cust['name']} ke liye amount likhein.", "action": None}
        return {"reply": f"Repayment preview: {cust['name']} se {money(amt)} wasool. Baqi udhaar {money(bal - amt)} rahega.",
                "action": {"type": "payment", "customer_id": cust["customer_id"], "amount": amt,
                           "summary": f"Repayment {cust['name']}: {money(amt)}"}}
    return {"reply": "Samajh nahi aaya.", "action": None}


def inventory_agent(intent):
    if intent["intent"] == "stock_query":
        for i, it in enumerate(intent["items"]):
            if it["product_id"] is None:
                return clarify_product(intent, i)
        lines = []
        for it in intent["items"]:
            p = product_by_id(it["product_id"])
            flag = " Minimum se kam hai." if p["min_stock"] > 0 and p["stock_qty"] <= p["min_stock"] else ""
            lines.append(f"{p['name']}: {p['stock_qty']:g} {p['unit']} (minimum {p['min_stock']:g}).{flag}")
        return {"reply": "\n".join(lines), "action": None}
    urgent = [s for s in stock_status() if s["urgent"]]
    if not urgent:
        return {"reply": "Sab cheezon ka stock minimum level se upar hai.", "action": None}
    lines = []
    for s in urgent:
        p = s["row"]
        extra = f", andaza {s['days_left']:.0f} din ka stock" if s["days_left"] is not None else ""
        lines.append(f"- {p['name']}: {p['stock_qty']:g} {p['unit']} bacha (kam az kam {p['min_stock']:g}){extra}")
    return {"reply": "Low stock alerts:\n" + "\n".join(lines), "action": None}


def advisor_agent(intent):
    budget = float(intent.get("budget") or 0)
    if budget <= 0:
        return {"reply": "Budget kitna hai? Misal: 5000 budget advice.", "action": None}
    urgent = sorted((s for s in stock_status() if s["urgent"]),
                    key=lambda s: (s["row"]["stock_qty"] / max(s["row"]["min_stock"], 1), -s["margin"]))
    remaining, lines = budget, []
    for s in urgent:
        p = s["row"]
        want = max(p["min_stock"] * 2 - p["stock_qty"], 1)
        qty = min(want, remaining // p["cost_price"] if p["cost_price"] else 0)
        if qty >= 1:
            cost = qty * p["cost_price"]
            remaining -= cost
            lines.append(f"- {qty:g} {p['unit']} {p['name']} = {money(cost)} (margin {s['margin']:.0f}%)")
    if not lines:
        return {"reply": f"Is budget mein koi zaroori cheez nahi aati. Bacha hua budget: {money(remaining)}.", "action": None}
    reply = f"Budget: {money(budget)}\nPehle yeh khareedein:\n" + "\n".join(lines) + f"\nBachat: {money(remaining)}"
    client = llm_client()
    if client:
        try:
            resp = client.chat.completions.create(
                model=GROQ_MODEL, temperature=0.3,
                messages=[{"role": "user", "content": "In one short Roman Urdu sentence, give a friendly tip for a "
                           "shopkeeper about this restocking list (do not change any numbers):\n" + reply}])
            reply += "\n\nTip: " + resp.choices[0].message.content.strip()
        except Exception:
            pass
    return {"reply": reply, "action": None}


def retrieve_product_sales(days=30):
    """Retrieve product sales aggregates with current inventory for grounded advice."""
    recent_start = (date.today() - timedelta(days=days - 1)).isoformat()
    previous_start = (date.today() - timedelta(days=(2 * days) - 1)).isoformat()
    previous_sales_count = query(
        "SELECT COUNT(*) AS n FROM sales WHERE status='confirmed' AND sale_date>=? AND sale_date<?",
        (previous_start, recent_start),
    )[0]["n"]
    rows = query(
        "SELECT p.product_id, p.name, p.category, p.unit, p.stock_qty, p.min_stock, "
        "p.cost_price, p.sale_price, "
        "COALESCE(SUM(CASE WHEN s.sale_date>=? THEN si.quantity ELSE 0 END),0) AS units_sold, "
        "COALESCE(SUM(CASE WHEN s.sale_date>=? THEN si.quantity*si.unit_price ELSE 0 END),0) AS revenue, "
        "COALESCE(SUM(CASE WHEN s.sale_date>=? THEN si.quantity*(si.unit_price-p.cost_price) ELSE 0 END),0) AS gross_profit, "
        "COALESCE(SUM(CASE WHEN s.sale_date<? THEN si.quantity ELSE 0 END),0) AS previous_units "
        "FROM products p "
        "LEFT JOIN sales s ON s.status='confirmed' AND s.sale_date>=? AND s.sale_date<=? "
        "LEFT JOIN sale_items si ON si.sale_id=s.sale_id AND si.product_id=p.product_id "
        "GROUP BY p.product_id ORDER BY units_sold DESC, revenue DESC, p.name",
        (recent_start, recent_start, recent_start, recent_start, previous_start, today()),
    )
    return [dict(row) for row in rows], days, previous_sales_count


def sales_analysis_agent(intent):
    products, days, previous_sales_count = retrieve_product_sales()
    sold = [p for p in products if p["units_sold"] > 0]
    if not products:
        return {
            "reply": "Abhi inventory mein products nahi hain. Pehle Records > Inventory mein products add karein.",
            "action": None,
        }
    if not sold:
        return {
            "reply": f"Pichle {days} din ki confirmed sales nahi milin. Sales record hone ke baad main best-sellers aur stock suggestions nikal sakta hoon.",
            "action": None,
        }

    top = sold[:5]
    lines = []
    for rank, product in enumerate(top, 1):
        trend = product["units_sold"] - product["previous_units"]
        trend_label = f"+{trend:g}" if trend > 0 else f"{trend:g}"
        previous = (
            f"vs previous {days} days: {trend_label} {product['unit']}"
            if previous_sales_count
            else "no previous-period sales to compare"
        )
        lines.append(
            f"{rank}. {product['name']}: {product['units_sold']:g} {product['unit']} sold, "
            f"{money(product['revenue'])} sales, approx. {money(product['gross_profit'])} gross profit; "
            f"stock {product['stock_qty']:g} (minimum {product['min_stock']:g}); "
            f"{previous}."
        )

    reorder = []
    for product in top:
        daily_demand = product["units_sold"] / days
        days_left = product["stock_qty"] / daily_demand if daily_demand else None
        if product["stock_qty"] <= product["min_stock"] or (days_left is not None and days_left <= 7):
            target_stock = max(product["min_stock"], math.ceil(daily_demand * 14))
            quantity = max(target_stock - product["stock_qty"], 0)
            reorder.append(
                f"- {product['name']}: {quantity:g} {product['unit']} tak replenish karein "
                f"(abhi {product['stock_qty']:g} {product['unit']} hain"
                + (f", recent pace par takreeban {days_left:.0f} din chalenge)." if days_left is not None else ").")
            )

    reply = (
        f"Shop records ka analysis — pichle {days} din (confirmed sales):\n"
        "Best sellers, sold quantity ke hisaab se:\n" + "\n".join(lines)
    )
    if reorder:
        reply += "\n\nData-based stock suggestion:\n" + "\n".join(reorder)
    else:
        reply += (
            f"\n\nTop seller {top[0]['name']} hai. Is waqt top sellers mein koi product "
            "minimum stock se neeche ya 7 din se kam stock par nahi."
        )

    context = "\n".join(
        f"{p['name']}: units={p['units_sold']:g}, revenue={p['revenue']:g}, "
        f"gross_profit={p['gross_profit']:g}, stock={p['stock_qty']:g}, "
        f"minimum={p['min_stock']:g}, previous_period_units={p['previous_units']:g}"
        for p in top
    )
    client = llm_client()
    if client:
        try:
            response = client.chat.completions.create(
                model=GROQ_MODEL,
                temperature=0.2,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are a shop inventory assistant. Answer briefly in the user's language. "
                            "Use only the retrieved product aggregates below. Do not invent products, "
                            "numbers, demand, or causes. Do not repeat numbers; the app displays exact figures. "
                            "Suggest what existing products to replenish. These are aggregate product data only; "
                            "do not ask for customer details.\n\nRetrieved shop records:\n" + context
                        ),
                    },
                    {"role": "user", "content": intent.get("question", "Kya stock zyada rakhna chahiye?")},
                ],
            )
            tip = response.choices[0].message.content
            if tip:
                reply += "\n\nAI suggestion (retrieved shop data par mabni): " + tip.strip()
        except Exception:
            reply += "\n\nAI explanation abhi available nahi; upar diye gaye figures aur suggestion local shop records se calculate kiye gaye hain."
    return {"reply": reply, "action": None}


def daily_summary(intent):
    sales = day_total("sales", "sale_date", "total_amount", today())
    exp = day_total("expenses", "expense_date", "amount", today())
    df = balances_df()
    top = df.iloc[0] if len(df) and df.iloc[0]["Balance"] > 0 else None
    low = [s["row"]["name"] for s in stock_status() if s["urgent"]]
    late = [e for e in udhaar_entries() if not e["archived"] and e["status"] == "Overdue"]
    reply = (f"Aaj ka hisaab:\nSales: {money(sales)}\nExpenses: {money(exp)}\n"
             f"Net cash movement (sales - expenses): {money(sales - exp)}\n"
             f"Low-stock items: {', '.join(low) if low else 'None'}\n"
             f"Overdue udhaar: {len(late)} entries, {money(sum(e['remaining'] for e in late))}\n"
             f"Top udhaar recovery: {top['Customer'] + ' - ' + money(top['Balance']) if top is not None else 'No pending balances'}.")
    return {"reply": reply, "action": None}


# --------------------------------------------------------------------------
# Coordinator (LangGraph if installed, plain router otherwise)
# --------------------------------------------------------------------------
class State(TypedDict, total=False):
    text: str
    intent: dict
    agents: list
    reply: str
    action: dict
    clarify: dict


def node_parse(state):
    if state.get("intent"):  # resuming after a tap-to-clarify choice
        return {}
    intent = parse_intent(state["text"])
    intent["question"] = state["text"]
    return {"intent": intent}


def make_node(agents, fn):
    def node(state):
        out = fn(state["intent"])
        return {"agents": agents, "reply": out["reply"], "action": out.get("action"), "clarify": out.get("clarify")}
    return node


def node_other(state):
    return {"agents": [], "action": None, "clarify": None, "reply": (
        "Main is message ko confidently samajh nahi saka. Aise likhein:\n- Aaj 2000 ki sale hui\n"
        "- Ali ko 3 oil udhaar diya\n- Sara ne 500 diye\n- 1500 ka expense transport\n- oil stock kitna hai?\n"
        "- Low stock check\n- 5000 budget advice")}


NODES = {
    "manager": make_node(["Business Manager"], business_manager),
    "inventory": make_node(["Inventory Intelligence"], inventory_agent),
    "advisor": make_node(["Inventory Intelligence", "AI Business Advisor"], advisor_agent),
    "sales_analysis": make_node(["Shop Records Retriever", "AI Business Advisor"], sales_analysis_agent),
    "summary": make_node(["Business Manager", "Inventory Intelligence", "AI Business Advisor"], daily_summary),
    "other": node_other,
}
ROUTES = {"sale": "manager", "expense": "manager", "payment": "manager", "balance": "manager",
          "udhaar_list": "manager", "sales_today": "manager", "low_stock": "inventory",
          "stock_query": "inventory", "restock_advice": "advisor", "sales_analysis": "sales_analysis",
          "summary": "summary"}


def route(state):
    return ROUTES.get(state["intent"]["intent"], "other")


@st.cache_resource
def build_graph():
    if StateGraph is None:
        return None
    g = StateGraph(State)
    g.add_node("parse", node_parse)
    for key, fn in NODES.items():
        g.add_node(key, fn)
        g.add_edge(key, END)
    g.set_entry_point("parse")
    g.add_conditional_edges("parse", route, {k: k for k in NODES})
    return g.compile()


def run_agents(text="", intent=None):
    state = {"text": text}
    if intent:
        state["intent"] = intent
    graph = build_graph()
    if graph:
        return graph.invoke(state)
    state.update(node_parse(state))
    state.update(NODES[route(state)](state))
    return state


# --------------------------------------------------------------------------
# Export and WhatsApp helpers
# --------------------------------------------------------------------------
def ledger_df():
    return query_df(
        'SELECT s.sale_date AS "Date", \'Sale (\' || s.payment_type || \')\' AS "Type", '
        'COALESCE(c.name,\'\') AS "Customer", '
        's.total_amount AS "Amount", s.status AS "Status", s.sale_id AS "Ref" FROM sales s '
        "LEFT JOIN customers c ON c.customer_id=s.customer_id "
        "UNION ALL SELECT expense_date, 'Expense: ' || category, '', amount, status, expense_id FROM expenses "
        "UNION ALL SELECT t.txn_date, 'Repayment', c.name, t.amount, t.status, t.transaction_id "
        "FROM credit_transactions t JOIN customers c ON c.customer_id=t.customer_id WHERE t.type='payment' "
        "UNION ALL SELECT t.txn_date, 'Udhaar given', c.name, t.amount, t.status, t.transaction_id "
        "FROM credit_transactions t JOIN customers c ON c.customer_id=t.customer_id "
        "WHERE t.type='udhaar' AND t.note NOT LIKE ? "
        'ORDER BY "Date" DESC, "Ref" DESC',
        ("Sale #%",),
    )


def inventory_df():
    return query_df('SELECT name AS "Product", aliases AS "Aliases", unit AS "Unit", stock_qty AS "Stock", '
                    'min_stock AS "Minimum", cost_price AS "Cost", sale_price AS "Price" FROM products ORDER BY name')


def csv_button(label, df, filename):
    st.download_button(label, df.to_csv(index=False).encode("utf-8"), filename, "text/csv")


def whatsapp_link(phone, text):
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("0"):
        digits = "92" + digits[1:]
    return f"https://wa.me/{digits}?text={quote(text)}" if digits else f"https://wa.me/?text={quote(text)}"


# --------------------------------------------------------------------------
# Streamlit user interface
# --------------------------------------------------------------------------
def add_message(role, content, **extra):
    st.session_state.messages.append({"role": role, "content": content, **extra})


def process_result(result, raw):
    intent = result.get("intent") or {}
    trail = {"agents": result.get("agents", []), "intent": intent.get("intent", "other"),
             "source": intent.get("source", "rules"), "confidence": intent.get("confidence", 0)}
    reply = result["reply"]
    st.session_state.pending = st.session_state.clarify = None
    if result.get("clarify"):
        st.session_state.clarify = {"intent": intent, "raw": raw, **result["clarify"]}
    elif result.get("action"):
        st.session_state.pending = {"action": result["action"], "preview": reply, "raw": raw, "agents": trail["agents"]}
        reply += "\n\nPreview ready hai. Confirm ya Cancel karein."
    add_message("assistant", reply, trail=trail)


def handle_message(text):
    add_message("user", text)
    process_result(run_agents(text=text), text)


PAGES = ["Dashboard", "Records", "Reports", "Invoice", "Chat", "About"]
ICONS = {
    "Dashboard": "📊", "Records": "📒", "Reports": "📄",
    "Invoice": "🧾", "Chat": "💬", "About": "ℹ️",
}
ALL_SHOP_FEATURES = {
    "Khata Book", "Stock Management", "Invoice Generate",
    "Staff Management", "Supplier Ledger", "Sales Reports",
}


def selected_shop_features():
    raw = str(st.session_state.auth.get("enabled_features") or "").strip()
    if not raw:
        return set(ALL_SHOP_FEATURES)
    return {feature.strip() for feature in raw.split(",") if feature.strip()}

WELCOME = ("Assalam o Alaikum! Aap Roman Urdu ya English mein likh sakte hain.\n\nTry: 'Ali ko 3 oil udhaar diya', "
           "'Sara ne 500 diye', '2000 ka expense', 'oil stock kitna hai?', "
           "'kis product ki sale zyada hai aur kya stock karun?'")
MAX_VISIBLE_MESSAGES = 40

CSS = """
<style>
:root {
    --ds-navy: #10284a;
    --ds-navy-deep: #0b1f3a;
    --ds-orange: #f36b0b;
    --ds-orange-dark: #c84c00;
    --ds-orange-hover: #ad4100;
    --ds-slate: #526783;
    --ds-border: #dfe6ef;
    --ds-page: #f7f8fb;
    --ds-surface: #ffffff;
}
[data-testid="stAppViewContainer"] {background:var(--ds-page);color:var(--ds-navy)}
[data-testid="stMain"] {background:transparent}
[data-testid="stHeader"] {background:rgba(247,248,251,.9)}
.block-container {padding-top:4rem;padding-bottom:3rem;max-width:1320px}
footer {visibility:hidden}
h1,h2,h3,h4 {color:var(--ds-navy);letter-spacing:-.02em}
p,li,label {color:var(--ds-navy)}
a {color:var(--ds-orange-dark)}
a:hover {color:var(--ds-navy)}
.brand {
    display:flex;align-items:center;gap:14px;
    background:linear-gradient(115deg,var(--ds-navy-deep),#193b66);
    color:#fff;padding:16px 20px;border-left:5px solid var(--ds-orange);
    border-radius:16px;margin-bottom:14px;box-shadow:0 10px 26px rgba(16,40,74,.12)
}
.brand .logo {font-size:20px;font-weight:800;letter-spacing:.5px;background:#ffffff1a;
 border-radius:12px;width:48px;height:48px;display:grid;place-items:center;flex:none;overflow:hidden}
.brand .logo img {width:48px;height:48px;object-fit:cover;object-position:left;border-radius:10px}
.brand .t {font-size:1.45rem;font-weight:800;line-height:1.3;color:#fff}
.brand .s {color:#d8e2f0;opacity:.95;font-size:.85rem;margin-top:2px;line-height:1.3}
[data-testid="stSidebar"] {background:var(--ds-navy-deep)}
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p,
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] li,
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] p,
[data-testid="stSidebar"] label,
[data-testid="stSidebar"] h1,[data-testid="stSidebar"] h2,
[data-testid="stSidebar"] h3,[data-testid="stSidebar"] h4,
[data-testid="stSidebar"] summary {color:#f5f7fb!important}
[data-testid="stSidebar"] .sidebar-features {
    color:#ffb36b!important;font-size:.82rem;margin:.1rem 0 0
}
[data-testid="stSidebar"] hr {border-color:#ffffff30}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] {gap:.2rem!important}
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] {margin-bottom:-.3rem}
[data-testid="stSidebar"] [data-testid="stBaseButton-primary"],
[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] {
    min-height:1.9rem;padding:.25rem .4rem
}
[data-testid="stSidebar"] [data-testid="stImage"] {margin-bottom:-.25rem}
[data-testid="stMetric"] {
    background:var(--ds-surface);border:1px solid var(--ds-border);
    border-top:3px solid var(--ds-orange);border-radius:14px;padding:14px 16px;
    box-shadow:0 5px 16px rgba(16,40,74,.045)
}
[data-testid="stMetricLabel"] p {color:var(--ds-slate);font-weight:600}
[data-testid="stMetricValue"] {color:var(--ds-navy);font-weight:750}
[data-testid="stVerticalBlockBorderWrapper"] {
    background:var(--ds-surface);border-color:var(--ds-border);border-radius:16px
}
[data-testid="stTabs"] button[role="tab"] {color:var(--ds-slate);font-weight:650}
[data-testid="stTabs"] button[role="tab"][aria-selected="true"] {
    color:var(--ds-navy);border-bottom-color:var(--ds-orange)
}
[data-testid="stSegmentedControl"] {background:#e8edf4;border-radius:12px;padding:4px}
[data-testid="stSegmentedControl"] button {border-radius:9px}
[data-testid="stBaseButton-primary"] {
    background:var(--ds-orange-dark)!important;border:1px solid var(--ds-orange-dark)!important;
    color:#fff!important;font-weight:700!important
}
[data-testid="stBaseButton-primary"]:hover {
    background:var(--ds-orange-hover)!important;border-color:var(--ds-orange-hover)!important
}
[data-testid="stBaseButton-secondary"],[data-testid="stDownloadButton"] button,
[data-testid="stLinkButton"] a {
    background:#fff!important;color:var(--ds-navy)!important;
    border:1px solid #cbd5e1!important;font-weight:650!important
}
[data-testid="stBaseButton-secondary"]:hover,[data-testid="stDownloadButton"] button:hover,
[data-testid="stLinkButton"] a:hover {
    color:var(--ds-orange-dark)!important;border-color:var(--ds-orange)!important;
    background:#fff8f2!important
}
[data-testid="stBaseButton-primary"],[data-testid="stBaseButton-secondary"],
[data-testid="stDownloadButton"] button,[data-testid="stLinkButton"] a {
    border-radius:10px;transition:background .15s ease,border-color .15s ease,transform .15s ease
}
[data-testid="stButton"] button:active,[data-testid="stDownloadButton"] button:active {transform:translateY(1px)}
[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] {
    background:#ffffff0b!important;border-color:#ffffff35!important;color:#fff!important
}
[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"]:hover {
    background:#ffffff1b!important;border-color:#ffffff70!important;color:#fff!important
}
input,textarea,[data-baseweb="select"] > div {
    border-radius:9px!important
}
input:focus,textarea:focus,[data-baseweb="select"]:focus-within {
    border-color:var(--ds-orange)!important;box-shadow:0 0 0 1px var(--ds-orange)!important
}
[data-testid="stDataFrame"],[data-testid="stTable"] {border:1px solid var(--ds-border);border-radius:12px;overflow:hidden}
[data-testid="stChatMessage"] {
    background:var(--ds-surface);border:1px solid var(--ds-border);border-radius:14px;
    padding:12px 16px;box-shadow:0 4px 14px rgba(16,40,74,.035)
}
[data-testid="stAlert"] {border-radius:12px}
[data-testid="stExpander"] {
    border-color:var(--ds-border);border-radius:12px;background:var(--ds-surface)
}
@media(max-width:640px) {
    .brand {padding:12px 14px;gap:10px}
    .brand .t {font-size:1.15rem}
    .block-container {padding-top:3.5rem;padding-left:.8rem;padding-right:.8rem}
    [data-testid="stMetric"] {padding:10px 12px}
}
</style>
"""


def inject_css():
    st.markdown(CSS, unsafe_allow_html=True)
    px.defaults.template = "plotly_white"
    px.defaults.color_discrete_sequence = [
        "#f36b0b", "#10284a", "#526783", "#ff9b52", "#8194ad",
    ]
    px.defaults.color_continuous_scale = ["#ffd7bc", "#f36b0b", "#10284a"]


def fmt(text):
    """Keep line breaks: Markdown needs two trailing spaces for a new line."""
    return text.replace("\n", "  \n")


def set_page(page):
    cur = st.session_state.get("cur_page", "Chat")
    if page != cur:
        st.session_state.history = (st.session_state.history + [cur])[-20:]
    st.session_state.cur_page = st.session_state.page = page


def nav_changed():
    page = st.session_state.page
    if page is None:  # tapping the active button again would deselect it
        page = st.session_state.cur_page
    set_page(page)


def go_back():
    if st.session_state.history:
        prev = st.session_state.history.pop()
        st.session_state.cur_page = st.session_state.page = prev


def clear_chat():
    st.session_state.messages = [{"role": "assistant", "content": WELCOME}]
    st.session_state.pending = st.session_state.clarify = None


def load_sample():
    seed_demo_data(force=True)


def render_pending():
    pend = st.session_state.pending
    if not pend:
        return
    with st.container(border=True):
        st.markdown("**Confirm change**")
        st.markdown(fmt(pend["preview"]))
        c1, c2, _ = st.columns([1.3, 1, 4])
        if c1.button("Confirm & Save", type="primary"):
            msg = execute_action(pend["action"], pend["raw"], pend["agents"])
            st.session_state.pending = None
            add_message("assistant", msg, trail={"agents": pend["agents"], "intent": "confirmed", "source": "user", "confidence": 1})
            st.rerun()
        if c2.button("Cancel"):
            st.session_state.pending = None
            add_message("assistant", "Theek hai, record save nahi kiya.")
            st.rerun()


def chat_tab():
    if not query("SELECT 1 FROM products LIMIT 1"):
        with st.container(border=True):
            st.markdown("**Welcome! Your shop is empty.**")
            st.write("Load a sample shop to try the app, or add your own products under Records, then Inventory.")
            st.button("Load sample shop data", type="primary", on_click=load_sample, key="empty_load")
    quick = [("Subah ka Hisaab", "Subah ka hisaab"), ("Low Stock", "Low stock check"), ("Udhaar List", "Udhaar list"),
             ("5,000 Budget Advice", "5000 budget advice"), ("Aaj ki Sales", "Aaj ki sales"),
             ("Sales Suggestion", "kis product ki sale zyada hai aur kya stock karun?")]
    for col, (label, text) in zip(st.columns(len(quick)), quick):
        if col.button(label, key="quick_" + label, width="stretch"):
            st.session_state.queued = text
            st.rerun()
    msgs = st.session_state.messages
    if len(msgs) > MAX_VISIBLE_MESSAGES:
        st.caption(f"Showing the latest {MAX_VISIBLE_MESSAGES} messages. Use Clear chat in the menu to start fresh.")
    for m in msgs[-MAX_VISIBLE_MESSAGES:]:
        with st.chat_message(m["role"], avatar="🛍" if m["role"] == "assistant" else "🧑‍💼"):
            st.markdown(fmt(m["content"]))
            t = m.get("trail")
            if t and t["agents"]:
                st.caption("🤖 " + " + ".join(t["agents"]) + f"  ·  understood by {t['source']} ({t['confidence']:.0%})")
    clar = st.session_state.clarify
    if clar:
        st.info("Clarification chahiye: ek option chunein.")
        for opt in clar["options"]:
            if st.button(opt["label"], key=f"opt_{clar['slot']}_{opt['value']}", width="stretch"):
                intent = apply_choice(clar["intent"], clar["slot"], opt["value"])
                add_message("user", opt["label"])
                process_result(run_agents(intent=intent), clar["raw"])
                st.rerun()


def dashboard_tab():
    period = st.segmented_control("Analysis period", ["7 days", "30 days", "90 days"], default="30 days")
    days = {"7 days": 7, "30 days": 30, "90 days": 90}[period]
    since = (date.today() - timedelta(days=days - 1)).isoformat()

    sales = query(
        "SELECT COALESCE(SUM(total_amount),0) AS t FROM sales "
        "WHERE sale_date>=? AND status='confirmed'", (since,)
    )[0]["t"]
    exp = query(
        "SELECT COALESCE(SUM(amount),0) AS t FROM expenses "
        "WHERE expense_date>=? AND status='confirmed'", (since,)
    )[0]["t"]
    gross_profit = query(
        "SELECT COALESCE(SUM((si.unit_price-p.cost_price)*si.quantity),0) AS p "
        "FROM sale_items si JOIN sales s ON s.sale_id=si.sale_id "
        "JOIN products p ON p.product_id=si.product_id "
        "WHERE s.sale_date>=? AND s.status='confirmed'", (since,)
    )[0]["p"]
    record_count = (
        query("SELECT COUNT(*) AS n FROM sales WHERE sale_date>=? AND status='confirmed'", (since,))[0]["n"]
        + query("SELECT COUNT(*) AS n FROM expenses WHERE expense_date>=? AND status='confirmed'", (since,))[0]["n"]
        + query("SELECT COUNT(*) AS n FROM credit_transactions WHERE txn_date>=? AND status='confirmed'", (since,))[0]["n"]
    )
    bal = balances_df()
    owing = bal[bal["Balance"] > 0]
    status = stock_status()
    low = [s for s in status if s["urgent"]]
    late = [e for e in udhaar_entries() if not e["archived"] and e["status"] == "Overdue"]

    a, b, c, d, e = st.columns(5)
    a.metric("Period sales", money(sales), f"{record_count} records")
    b.metric("Gross profit", money(gross_profit), f"{gross_profit / sales * 100:.1f}% margin" if sales else "No sales")
    c.metric("Expenses", money(exp))
    d.metric("Net profit", money(gross_profit - exp), "Gross profit - expenses")
    e.metric("Pending udhaar", money(owing["Balance"].sum()), f"{len(late)} overdue", delta_color="off")

    sales_df = query_df(
        'SELECT sale_date AS "Date", SUM(total_amount) AS "Sales" FROM sales '
        "WHERE sale_date>=? AND status='confirmed' GROUP BY sale_date", (since,)
    )
    expense_df = query_df(
        'SELECT expense_date AS "Date", SUM(amount) AS "Expenses" FROM expenses '
        "WHERE expense_date>=? AND status='confirmed' GROUP BY expense_date", (since,)
    )
    if not sales_df.empty:
        sales_df["Date"] = pd.to_datetime(sales_df["Date"])
    if not expense_df.empty:
        expense_df["Date"] = pd.to_datetime(expense_df["Date"])

    left, right = st.columns(2)
    with left:
        if sales_df.empty and expense_df.empty:
            st.info("Is period mein koi sales ya expense record nahi hai.")
        else:
            trend = pd.DataFrame({"Date": pd.date_range(since, date.today(), freq="D")})
            trend = trend.merge(sales_df, on="Date", how="left").merge(expense_df, on="Date", how="left")
            trend = trend.fillna({"Sales": 0, "Expenses": 0})
            st.plotly_chart(
                px.line(trend, x="Date", y=["Sales", "Expenses"], markers=True,
                        title=f"{days}-day sales and expense trend"),
                width="stretch",
            )

    stock = pd.DataFrame([{"Product": s["row"]["name"], "Stock": s["row"]["stock_qty"], "Minimum": s["row"]["min_stock"]}
                          for s in status])
    with right:
        if not stock.empty:
            st.plotly_chart(
                px.bar(stock, x="Product", y=["Stock", "Minimum"], barmode="group",
                       title="Stock vs minimum level"),
                width="stretch",
            )

    c1, c2 = st.columns(2)
    with c1:
        entries = udhaar_entries()
        active = [e for e in entries if not e["archived"]]
        labels = ["Paid", "Partial", "Pending", "Overdue"]
        counts = [
            sum(e["status"] == "Paid" for e in active),
            sum(e["status"] == "Partial" for e in active),
            sum(e["status"] == "Pending" for e in active),
            sum(e["status"] == "Overdue" for e in active),
        ]
        if sum(counts):
            st.plotly_chart(
                px.pie(names=labels, values=counts, hole=0.45, title="Udhaar status"),
                width="stretch",
            )
        else:
            st.info("Koi udhaar record nahi hai.")
    with c2:
        st.subheader("Low stock alerts")
        if low:
            st.dataframe(
                pd.DataFrame([{"Product": s["row"]["name"], "Stock": s["row"]["stock_qty"],
                               "Minimum": s["row"]["min_stock"]} for s in low]),
                width="stretch",
                hide_index=True,
            )
        else:
            st.success("Sab cheezon ka stock theek hai.")

    l2, r2 = st.columns(2)
    with l2:
        st.subheader("Top udhaar")
        if owing.empty:
            st.success("Koi udhaar baqi nahi.")
        else:
            st.dataframe(owing[["Customer", "Balance"]].head(5), width="stretch", hide_index=True)
    with r2:
        st.subheader("Record summary")
        st.metric("Total transaction records", record_count)


def report_period_range(period, reference_date):
    if period == "Daily":
        return reference_date, reference_date
    if period == "Weekly":
        start = reference_date - timedelta(days=reference_date.weekday())
        return start, start + timedelta(days=6)
    if period == "Monthly":
        start = reference_date.replace(day=1)
        end = reference_date.replace(day=calendar.monthrange(reference_date.year, reference_date.month)[1])
        return start, end
    if period == "Annual":
        return date(reference_date.year, 1, 1), date(reference_date.year, 12, 31)
    raise ValueError(f"Unsupported report period: {period}")


def build_shop_report(start, end):
    start_text, end_text = start.isoformat(), end.isoformat()
    sales = query_df(
        'SELECT s.sale_date AS "Date", s.sale_id AS "Sale", s.payment_type AS "Payment", '
        'COALESCE(c.name,\'\') AS "Customer", s.total_amount AS "Amount" '
        "FROM sales s LEFT JOIN customers c ON c.customer_id=s.customer_id "
        "WHERE s.status='confirmed' AND s.sale_date BETWEEN ? AND ? ORDER BY s.sale_date,s.sale_id",
        (start_text, end_text),
    )
    product_sales = query_df(
        'SELECT p.name AS "Product", p.unit AS "Unit", SUM(si.quantity) AS "Quantity", '
        'SUM(si.quantity*si.unit_price) AS "Sales", '
        'SUM(si.quantity*(si.unit_price-p.cost_price)) AS "EstimatedGrossProfit" '
        "FROM sale_items si JOIN sales s ON s.sale_id=si.sale_id "
        "JOIN products p ON p.product_id=si.product_id "
        "WHERE s.status='confirmed' AND s.sale_date BETWEEN ? AND ? "
        'GROUP BY p.product_id ORDER BY "Quantity" DESC, "Sales" DESC',
        (start_text, end_text),
    )
    expenses = query_df(
        'SELECT expense_date AS "Date", category AS "Category", note AS "Note", amount AS "Amount" '
        "FROM expenses WHERE status='confirmed' AND expense_date BETWEEN ? AND ? "
        "ORDER BY expense_date,expense_id",
        (start_text, end_text),
    )
    expense_categories = query_df(
        'SELECT category AS "Category", SUM(amount) AS "Amount" FROM expenses '
        "WHERE status='confirmed' AND expense_date BETWEEN ? AND ? "
        'GROUP BY category ORDER BY "Amount" DESC',
        (start_text, end_text),
    )
    udhaar = query_df(
        'SELECT t.txn_date AS "Date", CASE WHEN t.type=\'udhaar\' THEN \'Udhaar given\' ELSE \'Repayment\' END AS "Type", '
        'c.name AS "Customer", t.amount AS "Amount", t.note AS "Note" '
        "FROM credit_transactions t JOIN customers c ON c.customer_id=t.customer_id "
        "WHERE t.status='confirmed' AND t.txn_date BETWEEN ? AND ? "
        "ORDER BY t.txn_date,t.transaction_id",
        (start_text, end_text),
    )

    sales_total = float(sales["Amount"].sum()) if not sales.empty else 0.0
    expense_total = float(expenses["Amount"].sum()) if not expenses.empty else 0.0
    gross_profit = float(product_sales["EstimatedGrossProfit"].sum()) if not product_sales.empty else 0.0
    credit_given = float(udhaar.loc[udhaar["Type"] == "Udhaar given", "Amount"].sum()) if not udhaar.empty else 0.0
    repayments = float(udhaar.loc[udhaar["Type"] == "Repayment", "Amount"].sum()) if not udhaar.empty else 0.0
    balances = balances_df()
    outstanding = float(balances["Balance"].clip(lower=0).sum()) if not balances.empty else 0.0
    summary = pd.DataFrame([
        {"Metric": "Period", "Value": f"{start_text} to {end_text}"},
        {"Metric": "Confirmed sales", "Value": sales_total},
        {"Metric": "Estimated gross profit", "Value": gross_profit},
        {"Metric": "Expenses", "Value": expense_total},
        {"Metric": "Estimated net profit", "Value": gross_profit - expense_total},
        {"Metric": "Udhaar given in period", "Value": credit_given},
        {"Metric": "Repayments received in period", "Value": repayments},
        {"Metric": "Current outstanding udhaar", "Value": outstanding},
        {"Metric": "Sales records", "Value": len(sales)},
        {"Metric": "Expense records", "Value": len(expenses)},
        {"Metric": "Udhaar/payment records", "Value": len(udhaar)},
    ])
    return {
        "summary": summary,
        "sales": sales,
        "product_sales": product_sales,
        "expenses": expenses,
        "expense_categories": expense_categories,
        "udhaar": udhaar,
        "balances": balances[balances["Balance"] > 0].sort_values("Balance", ascending=False),
    }


def shop_report_pdf(report, start, end):
    if SimpleDocTemplate is None:
        raise RuntimeError("PDF report support requires reportlab. Install dependencies from requirements.txt.")
    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=landscape(A4), rightMargin=24, leftMargin=24)
    styles = getSampleStyleSheet()
    body = styles["BodyText"]
    body.fontSize = 7
    body.leading = 9
    elements = [
        Paragraph("DukaanSaathi AI - Shop report", styles["Title"]),
        Paragraph(f"Period: {start.isoformat()} to {end.isoformat()}", styles["Normal"]),
        Spacer(1, 12),
    ]
    sections = [
        ("Summary", report["summary"]),
        ("Sales", report["sales"]),
        ("Product performance", report["product_sales"]),
        ("Expenses by category", report["expense_categories"]),
        ("Expenses", report["expenses"]),
        ("Udhaar and repayments", report["udhaar"]),
        ("Current customer balances", report["balances"]),
    ]
    for heading, frame in sections:
        elements.append(Paragraph(escape(heading), styles["Heading2"]))
        if frame.empty:
            elements.extend([Paragraph("No records for this period.", body), Spacer(1, 8)])
            continue
        data = [[Paragraph(escape(str(column)), body) for column in frame.columns]]
        for row in frame.itertuples(index=False, name=None):
            cells = []
            for value in row:
                if pd.isna(value):
                    rendered = ""
                elif isinstance(value, (int, float)):
                    rendered = f"{value:,.2f}"
                else:
                    rendered = str(value)
                cells.append(Paragraph(escape(rendered), body))
            data.append(cells)
        column_width = (doc.width / len(frame.columns)) if len(frame.columns) else doc.width
        table = Table(data, colWidths=[column_width] * len(frame.columns), repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#10284a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5e1")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        elements.extend([table, Spacer(1, 10)])
    doc.build(elements)
    return output.getvalue()


def reports_tab():
    if "Sales Reports" not in selected_shop_features():
        st.info("Sales Reports feature account setup mein select nahi ki gayi.")
        return
    st.subheader("Shop report")
    st.caption("Sales, estimated profit, expenses, udhaar, repayments, and product performance.")
    if "generated_report_period" not in st.session_state:
        st.session_state.generated_report_period = "Daily"
        st.session_state.generated_report_date = today()

    with st.form("shop_report_form"):
        period = st.selectbox(
            "Report frequency",
            ["Daily", "Weekly", "Monthly", "Annual"],
            index=["Daily", "Weekly", "Monthly", "Annual"].index(
                st.session_state.generated_report_period
            ),
            key="report_period_input",
        )
        reference = st.date_input(
            "Choose a date in the period",
            value=date.fromisoformat(st.session_state.generated_report_date),
            key="report_date_input",
        )
        submitted = st.form_submit_button("Generate report", type="primary")
    if submitted:
        st.session_state.generated_report_period = period
        st.session_state.generated_report_date = reference.isoformat()

    period = st.session_state.generated_report_period
    reference = date.fromisoformat(st.session_state.generated_report_date)
    start, end = report_period_range(period, reference)
    report = build_shop_report(start, end)
    st.markdown(f"**{period} report:** {start.isoformat()} to {end.isoformat()}")
    st.caption("Gross/net profit are estimates using each product's current cost price. Outstanding udhaar is current.")

    a, b, c, d, e = st.columns(5)
    metrics = report["summary"].set_index("Metric")["Value"]
    a.metric("Sales", money(metrics["Confirmed sales"]))
    b.metric("Gross profit", money(metrics["Estimated gross profit"]))
    c.metric("Expenses", money(metrics["Expenses"]))
    d.metric("Net profit", money(metrics["Estimated net profit"]))
    e.metric("Outstanding udhaar", money(metrics["Current outstanding udhaar"]))

    pdf_report = shop_report_pdf(report, start, end)
    st.download_button(
        "Download report PDF",
        pdf_report,
        file_name=f"shop_report_{start}_{end}.pdf",
        mime="application/pdf",
    )
    csv_button("Download summary CSV", report["summary"], f"shop_report_{start}_{end}_summary.csv")
    sales_tab, products_tab, expenses_tab, udhaar_tab = st.tabs(
        ["Sales", "Product performance", "Expenses", "Udhaar & repayments"]
    )
    with sales_tab:
        st.dataframe(report["sales"], width="stretch", hide_index=True)
        csv_button("Download sales CSV", report["sales"], f"shop_report_{start}_{end}_sales.csv")
    with products_tab:
        st.dataframe(report["product_sales"], width="stretch", hide_index=True)
        csv_button("Download product performance CSV", report["product_sales"],
                   f"shop_report_{start}_{end}_products.csv")
    with expenses_tab:
        st.dataframe(report["expense_categories"], width="stretch", hide_index=True)
        st.dataframe(report["expenses"], width="stretch", hide_index=True)
        csv_button("Download expenses CSV", report["expenses"], f"shop_report_{start}_{end}_expenses.csv")
    with udhaar_tab:
        st.dataframe(report["udhaar"], width="stretch", hide_index=True)
        st.subheader("Current customer balances")
        st.dataframe(report["balances"], width="stretch", hide_index=True)
        csv_button("Download udhaar CSV", report["udhaar"], f"shop_report_{start}_{end}_udhaar.csv")


STATUS_LABEL = {"Paid": "✅ Paid", "Overdue": "⚠️ Overdue", "Partial": "🟡 Partial", "Pending": "🕒 Pending"}


def entry_label(e):
    return f"#{e['id']}  {e['name']}  {money(e['amount'])}  taken {e['txn_date']}  ({e['status']})"


def pick_entry(entries, label, key):
    labels = {entry_label(e): e for e in entries}
    return labels[st.selectbox(label, list(labels), key=key)]


def stage(action, preview, agents=("Business Manager",), raw="Udhaar khata"):
    st.session_state.pending = {"action": action, "preview": preview, "raw": raw, "agents": list(agents)}
    st.rerun()


def udhaar_section():
    entries = udhaar_entries()
    active = [e for e in entries if not e["archived"]]
    open_ = [e for e in active if e["remaining"] > 0.005]
    late = [e for e in open_ if e["status"] == "Overdue"]
    m1, m2, m3 = st.columns(3)
    m1.metric("Total unpaid", money(sum(e["remaining"] for e in open_)), f"{len(open_)} entries", delta_color="off")
    m2.metric("Overdue", money(sum(e["remaining"] for e in late)), f"{len(late)} entries", delta_color="off")
    m3.metric("Paid entries", sum(1 for e in active if e["status"] == "Paid"))

    f1, f2 = st.columns([3, 2], vertical_alignment="center")
    view = f1.radio("Show", ["Unpaid", "Overdue", "Paid", "All"], horizontal=True, key="ud_view")
    with_removed = f2.checkbox("Include removed (archived) entries", key="ud_arch")
    rows = entries if with_removed else active
    rows = [e for e in rows if view == "All" or (view == "Paid" and e["status"] == "Paid")
            or (view == "Overdue" and e["status"] == "Overdue")
            or (view == "Unpaid" and e["remaining"] > 0.005)]
    df = pd.DataFrame([{"ID": e["id"], "Customer": e["name"], "Taken": e["txn_date"], "Return by": e["due_date"] or "-",
                        "Amount": e["amount"], "Paid": e["paid"], "Remaining": e["remaining"],
                        "Status": STATUS_LABEL[e["status"]] + (" (removed)" if e["archived"] else ""),
                        "Note": e["note"]} for e in rows])
    if df.empty:
        st.info("Is filter mein koi udhaar entry nahi hai.")
    else:
        st.dataframe(df, width="stretch", hide_index=True)
        csv_button("Export Udhaar CSV", df, "udhaar.csv")

    t_add, t_pay, t_due, t_rm = st.tabs(["Add udhaar", "Record payment", "Change return date", "Remove from list"])
    with t_add:
        customers = get_customers()
        customer_options = {customer_label(c): c["customer_id"] for c in customers}
        customer_options["+ New customer"] = None
        who = st.selectbox("Customer", list(customer_options), key="ud_who")
        is_new_customer = who == "+ New customer"
        new_name = st.text_input("New customer name", key="ud_new").strip() if is_new_customer else ""
        new_phone = st.text_input("Phone (optional)", key="ud_new_phone").strip() if is_new_customer else ""
        c1, c2, c3 = st.columns(3)
        amt = c1.number_input("Amount (PKR)", min_value=0.0, step=100.0, key="ud_amt")
        taken = c2.date_input("Date taken", value=date.today(), key="ud_taken")
        due = c3.date_input("Return by", value=date.today() + timedelta(days=DEFAULT_CREDIT_DAYS), key="ud_due")
        note = st.text_input("Note (optional)", key="ud_note", placeholder="e.g. ration, shaadi ka saman")
        if st.button("Preview udhaar entry", type="primary", key="ud_add_btn"):
            selected_customer_id = customer_options[who]
            name = new_name if is_new_customer else customer_by_id(selected_customer_id)["name"]
            if not name:
                st.error("Customer ka naam likhein.")
            elif amt <= 0:
                st.error("Amount zero se zyada hona chahiye.")
            elif due < taken:
                st.error("Return date, taken date se pehle nahi ho sakti.")
            else:
                stage({"type": "udhaar_add", "customer_id": selected_customer_id,
                       "customer_new": name if is_new_customer else None, "customer_phone": new_phone,
                       "amount": amt, "txn_date": taken.isoformat(), "due_date": due.isoformat(),
                       "note": note, "summary": f"Udhaar added: {name} {money(amt)} (return by {due})"},
                      f"Udhaar preview: {name} ko {money(amt)}, liya {taken}, wapsi {due}.")
    with t_pay:
        if not open_:
            st.success("Koi unpaid udhaar nahi hai.")
        else:
            e = pick_entry(open_, "Which entry was paid?", "ud_pay_sel")
            got = st.number_input("Amount received (PKR)", min_value=min(1.0, float(e["remaining"])), max_value=float(e["remaining"]),
                                  value=float(e["remaining"]), step=100.0, key=f"ud_got_{e['id']}")
            p1, p2 = st.columns(2)
            for col, label, value in ((p1, "Preview payment", got), (p2, "Mark fully paid", e["remaining"])):
                if col.button(label, key=f"{label}_{e['id']}", type="primary" if label == "Mark fully paid" else "secondary"):
                    stage({"type": "payment", "customer_id": e["customer_id"], "amount": value, "applies_to": e["id"],
                           "summary": f"Repayment {e['name']}: {money(value)} (entry #{e['id']})"},
                          f"Payment preview: {e['name']} se {money(value)}. Entry #{e['id']} ka baqi "
                          f"{money(e['remaining'] - value)} rahega.", raw="Udhaar payment")
    with t_due:
        if not open_:
            st.info("Koi unpaid udhaar nahi hai.")
        else:
            e = pick_entry(open_, "Which entry?", "ud_due_sel")
            default = date.fromisoformat(e["due_date"]) if e["due_date"] else date.today() + timedelta(days=DEFAULT_CREDIT_DAYS)
            new_due = st.date_input("New return date", value=default, key=f"ud_newdue_{e['id']}")
            if st.button("Preview new date", key=f"ud_dbtn_{e['id']}"):
                stage({"type": "udhaar_due", "txn_id": e["id"], "new_due": new_due.isoformat(), "old_due": e["due_date"],
                       "summary": f"Return date changed: {e['name']} entry #{e['id']} to {new_due}"},
                      f"Return date preview: {e['name']}, entry #{e['id']} ki nayi wapsi {new_due}.")
    with t_rm:
        paid_ids = [e["id"] for e in active if e["status"] == "Paid"]
        if not active:
            st.info("List khali hai.")
        else:
            e = pick_entry(active, "Entry to remove", "ud_rm_sel")
            if e["status"] == "Paid":
                st.success("Yeh udhaar paid hai. List se hata sakte hain (history save rehti hai).")
                if st.button("Remove from list", key=f"ud_arch_{e['id']}"):
                    stage({"type": "udhaar_archive", "ids": [e["id"]],
                           "summary": f"Removed paid udhaar: {e['name']} entry #{e['id']}"},
                          f"Preview: {e['name']} ki paid entry #{e['id']} list se hat jayegi.")
            elif e["paid"] <= 0.005:
                st.warning("Yeh udhaar abhi unpaid hai. Sirf galat entry ho to delete karein, is se customer ka balance kam ho jayega.")
                if st.button("Delete entry (entered by mistake)", key=f"ud_del_{e['id']}"):
                    stage({"type": "udhaar_remove", "txn_id": e["id"],
                           "summary": f"Deleted udhaar: {e['name']} {money(e['amount'])} entry #{e['id']}"},
                          f"Preview: {e['name']} ki {money(e['amount'])} wali entry delete hogi aur balance kam ho jayega.")
            else:
                st.info("Is entry par partial payment ho chuki hai. Pehle baqi payment record karein, phir list se hataein.")
        if paid_ids and st.button(f"Remove all {len(paid_ids)} paid entries from list", key="ud_arch_all"):
            stage({"type": "udhaar_archive", "ids": paid_ids, "summary": f"Removed {len(paid_ids)} paid udhaar entries"},
                  f"Preview: {len(paid_ids)} paid entries list se hat jayengi (history save rehti hai).")

    with st.expander("Add customer"):
        with st.form("customer_form", clear_on_submit=True):
            customer_name_input = st.text_input("Customer name")
            customer_phone_input = st.text_input("Phone (optional)")
            if st.form_submit_button("Save customer"):
                name = customer_name_input.strip()
                if not name:
                    st.error("Customer ka naam likhein.")
                else:
                    with closing(connect()) as conn:
                        customer_id = insert_id(
                            conn,
                            "INSERT INTO customers(name,phone) VALUES(?,?)",
                            (name, customer_phone_input.strip()),
                            "customer_id",
                        )
                        conn.commit()
                    st.success(f"Customer saved as #{customer_id}.")
                    st.rerun()

    with st.expander("Customer balances and WhatsApp reminders"):
        bal = balances_df()
        if bal.empty:
            st.info("Abhi koi customer nahi hai.")
        else:
            st.dataframe(bal, width="stretch", hide_index=True)
            labels = {
                f"{row['Customer']} — {row['Phone'] or 'no phone'} (#{int(row['ID'])})": int(row["ID"])
                for row in bal.to_dict("records")
            }
            who = st.selectbox("Customer", list(labels), key="wa_who")
            customer_id = labels[who]
            row = bal[bal["ID"] == customer_id].iloc[0]
            with st.form("phone_form"):
                phone = st.text_input("WhatsApp number (e.g. 0300 1234567)", value=row["Phone"] or "")
                if st.form_submit_button("Save number"):
                    with closing(connect()) as conn:
                        conn.execute("UPDATE customers SET phone=? WHERE customer_id=?", (phone.strip(), customer_id))
                        conn.commit()
                    st.rerun()
            if row["Balance"] > 0:
                msg = (f"Assalam o Alaikum {row['Customer']}, aap ka {money(row['Balance'])} udhaar baqi hai. "
                       "Jab suhoolat ho ada kar dein. Shukriya!")
                st.code(msg, language=None)
                st.link_button("Open WhatsApp reminder", whatsapp_link(row["Phone"], msg))


def staff_section():
    st.subheader("Staff Management")
    staff_rows = query_df(
        'SELECT staff_id AS "ID", name AS "Name", phone AS "Phone", role AS "Role", '
        'salary AS "Salary", status AS "Status" FROM staff ORDER BY staff_id'
    )
    if staff_rows.empty:
        st.info("Abhi koi staff member add nahi hua.")
    else:
        st.dataframe(staff_rows, width="stretch", hide_index=True)

    with st.form("staff_form", clear_on_submit=True):
        c1, c2, c3 = st.columns(3)
        name = c1.text_input("Staff name")
        phone = c2.text_input("Phone")
        role = c3.text_input("Role", placeholder="Cashier / Sales")
        salary = st.number_input("Monthly salary (PKR)", min_value=0.0, step=1000.0)
        if st.form_submit_button("Add staff member", type="primary"):
            if not name.strip():
                st.error("Staff ka naam likhein.")
            else:
                with closing(connect()) as conn:
                    conn.execute(
                        "INSERT INTO staff(name,phone,role,salary,status) VALUES(?,?,?,?, 'active')",
                        (name.strip(), phone.strip(), role.strip(), salary),
                    )
                    conn.commit()
                st.success("Staff member saved.")
                st.rerun()

    staff = query("SELECT staff_id,name,salary FROM staff WHERE status='active' ORDER BY name")
    if not staff:
        return

    staff_options = {f"{row['name']} (#{row['staff_id']})": row for row in staff}
    staff_label = st.selectbox("Select staff member", list(staff_options), key="staff_selected")
    selected_staff = staff_options[staff_label]
    staff_id = int(selected_staff["staff_id"])

    payment_totals = query(
        "SELECT payment_type,COALESCE(SUM(amount),0) AS total FROM staff_payments "
        "WHERE staff_id=? GROUP BY payment_type",
        (staff_id,),
    )
    totals = {row["payment_type"]: row["total"] for row in payment_totals}
    a, b, c = st.columns(3)
    a.metric("Monthly salary", money(selected_staff["salary"]))
    b.metric("Salary paid", money(totals.get("salary", 0)))
    c.metric("Advances", money(totals.get("advance", 0)))

    attendance_tab, payment_tab, history_tab = st.tabs(["Attendance", "Salary & advances", "History"])
    with attendance_tab:
        with st.form("staff_attendance_form", clear_on_submit=True):
            attendance_date = st.date_input("Attendance date", value=date.today())
            attendance_status = st.selectbox("Status", ["present", "absent", "leave", "half-day"])
            attendance_note = st.text_input("Note (optional)")
            if st.form_submit_button("Save attendance", type="primary"):
                with closing(connect()) as conn:
                    conn.execute(
                        "INSERT INTO staff_attendance(staff_id,attendance_date,status,note) VALUES(?,?,?,?) "
                        "ON CONFLICT(staff_id,attendance_date) DO UPDATE SET "
                        "status=excluded.status,note=excluded.note",
                        (staff_id, attendance_date.isoformat(), attendance_status, attendance_note.strip()),
                    )
                    conn.commit()
                st.success("Attendance saved.")
                st.rerun()
    with payment_tab:
        with st.form("staff_payment_form", clear_on_submit=True):
            payment_type = st.selectbox("Payment type", ["salary", "advance"])
            amount = st.number_input("Amount (PKR)", min_value=1.0, step=1000.0)
            payment_date = st.date_input("Payment date", value=date.today())
            salary_month = ""
            if payment_type == "salary":
                salary_month = st.text_input(
                    "Salary month (YYYY-MM)", value=date.today().strftime("%Y-%m")
                ).strip()
            payment_note = st.text_input("Note (optional)")
            if st.form_submit_button("Record payment", type="primary"):
                if payment_type == "salary" and not re.fullmatch(r"\d{4}-\d{2}", salary_month):
                    st.error("Salary month YYYY-MM format mein likhein.")
                else:
                    with closing(connect()) as conn:
                        conn.execute(
                            "INSERT INTO staff_payments(staff_id,payment_type,amount,payment_date,salary_month,note) "
                            "VALUES(?,?,?,?,?,?)",
                            (staff_id, payment_type, amount, payment_date.isoformat(), salary_month,
                             payment_note.strip()),
                        )
                        conn.commit()
                    st.success(f"{payment_type.title()} payment saved.")
                    st.rerun()
    with history_tab:
        attendance = query_df(
            'SELECT attendance_date AS "Date", status AS "Status", note AS "Note" '
            'FROM staff_attendance WHERE staff_id=? ORDER BY attendance_date DESC',
            (staff_id,),
        )
        payments = query_df(
            'SELECT payment_date AS "Date", payment_type AS "Type", amount AS "Amount", '
            'salary_month AS "Salary month", note AS "Note" FROM staff_payments '
            'WHERE staff_id=? ORDER BY payment_date DESC,payment_id DESC',
            (staff_id,),
        )
        st.markdown("**Attendance history**")
        st.dataframe(attendance, width="stretch", hide_index=True)
        st.markdown("**Salary and advance history**")
        st.dataframe(payments, width="stretch", hide_index=True)


def supplier_section():
    st.subheader("Supplier Ledger")
    suppliers = query("SELECT supplier_id,name,phone,note FROM suppliers ORDER BY name")
    if not suppliers:
        st.info("Abhi koi supplier add nahi hua.")
    with st.expander("Add supplier"):
        with st.form("supplier_form", clear_on_submit=True):
            name = st.text_input("Supplier name")
            phone = st.text_input("Phone")
            note = st.text_input("Note")
            if st.form_submit_button("Save supplier"):
                if not name.strip():
                    st.error("Supplier ka naam likhein.")
                else:
                    with closing(connect()) as conn:
                        conn.execute("INSERT INTO suppliers(name,phone,note) VALUES(?,?,?)",
                                     (name.strip(), phone.strip(), note.strip()))
                        conn.commit()
                    st.success("Supplier saved.")
                    st.rerun()
    if suppliers:
        options = {f"{row['name']} ({row['phone'] or 'no phone'})": int(row["supplier_id"]) for row in suppliers}
        supplier_id = options[st.selectbox("Supplier", list(options))]
        tx = query_df(
            'SELECT transaction_id AS "ID", type AS "Type", amount AS "Amount", txn_date AS "Date", '
            'note AS "Note", status AS "Status" FROM supplier_transactions '
            'WHERE supplier_id=? ORDER BY transaction_id DESC',
            (supplier_id,),
        )
        purchases = tx.loc[tx["Type"] == "purchase", "Amount"].sum() if not tx.empty else 0
        payments = tx.loc[tx["Type"] == "payment", "Amount"].sum() if not tx.empty else 0
        c1, c2, c3 = st.columns(3)
        c1.metric("Purchased", money(purchases))
        c2.metric("Paid", money(payments))
        c3.metric("Balance", money(purchases - payments))
        if tx.empty:
            st.caption("No supplier transactions yet.")
        else:
            st.dataframe(tx, width="stretch", hide_index=True)
        with st.form("supplier_tx_form", clear_on_submit=True):
            tx_type = st.selectbox("Transaction", ["purchase", "payment"])
            amount = st.number_input("Amount (PKR)", min_value=0.0, step=100.0)
            txn_date = st.date_input("Date", value=date.today())
            tx_note = st.text_input("Note")
            if st.form_submit_button("Save transaction", type="primary"):
                if amount <= 0:
                    st.error("Amount zero se zyada hona chahiye.")
                else:
                    with closing(connect()) as conn:
                        conn.execute(
                            "INSERT INTO supplier_transactions(supplier_id,type,amount,txn_date,note,status) "
                            "VALUES(?,?,?,?,?, 'confirmed')",
                            (supplier_id, tx_type, amount, txn_date.isoformat(), tx_note.strip()),
                        )
                        conn.commit()
                    st.success("Supplier transaction saved.")
                    st.rerun()


def invoice_pdf(invoice_id, customer_name, invoice_date, items, subtotal, discount, total, paid, note):
    if SimpleDocTemplate is None:
        return None
    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4)
    styles = getSampleStyleSheet()
    elements = [
        Paragraph("DukaanSaathi AI", styles["Title"]),
        Paragraph(f"Invoice #{invoice_id}", styles["Heading2"]),
        Paragraph(f"Date: {escape(str(invoice_date))}", styles["Normal"]),
        Paragraph(f"Customer: {escape(str(customer_name))}", styles["Normal"]),
        Spacer(1, 12),
    ]
    table_data = [["Item", "Qty", "Unit Price", "Line Total"]]
    table_data.extend([[row["name"], f"{row['qty']:g}", money(row["price"]), money(row["qty"] * row["price"])]
                       for row in items])
    table_data.extend([["", "", "Subtotal", money(subtotal)], ["", "", "Discount", money(discount)],
                       ["", "", "Total", money(total)], ["", "", "Paid", money(paid)],
                       ["", "", "Balance", money(total - paid)]])
    table = Table(table_data, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#10284a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
    ]))
    elements.extend([table, Spacer(1, 12), Paragraph(escape(str(note or "Shukriya!")), styles["Normal"])])
    doc.build(elements)
    return output.getvalue()


def create_invoice(invoice_date, customer_id, customer_name, product_id, quantity,
                   unit_price, discount, paid, note=""):
    customer_name = customer_name.strip()
    if not customer_name:
        raise ValueError("Customer ka naam likhein.")
    if quantity <= 0 or unit_price < 0 or discount < 0 or paid < 0:
        raise ValueError("Quantity, price, discount aur paid amount valid hone chahiye.")
    subtotal = quantity * unit_price
    if discount > subtotal:
        raise ValueError("Discount subtotal se zyada nahi ho sakta.")
    total = subtotal - discount
    if paid > total:
        raise ValueError("Paid amount invoice total se zyada nahi ho sakta.")

    with closing(connect()) as conn:
        product = conn.execute(
            "SELECT name,stock_qty FROM products WHERE product_id=?",
            (product_id,),
        ).fetchone()
        if product is None:
            raise ValueError("Selected product ab available nahi hai.")
        if quantity > product["stock_qty"]:
            raise ValueError(f"Sirf {product['stock_qty']:g} stock available hai.")

        if customer_id is not None:
            customer = conn.execute(
                "SELECT name FROM customers WHERE customer_id=?",
                (customer_id,),
            ).fetchone()
            if customer is None:
                raise ValueError("Selected customer ab available nahi hai.")
            customer_name = customer["name"]
        elif paid < total:
            customer_id = insert_id(
                conn, "INSERT INTO customers(name) VALUES(?)", (customer_name,), "customer_id"
            )

        updated = conn.execute(
            "UPDATE products SET stock_qty=stock_qty-? WHERE product_id=? AND stock_qty>=?",
            (quantity, product_id, quantity),
        )
        if updated.rowcount != 1:
            raise ValueError("Stock ab invoice quantity ke liye kaafi nahi hai.")

        invoice_id = insert_id(
            conn,
            "INSERT INTO invoices(invoice_date,customer_id,customer_name,subtotal,discount,total,paid,note,status) "
            "VALUES(?,?,?,?,?,?,?,?, 'confirmed')",
            (invoice_date.isoformat(), customer_id, customer_name, subtotal, discount, total, paid, note.strip()),
            "invoice_id",
        )
        conn.execute(
            "INSERT INTO invoice_items(invoice_id,product_name,quantity,unit_price,line_total) VALUES(?,?,?,?,?)",
            (invoice_id, product["name"], quantity, unit_price, total),
        )
        sale_id = insert_id(
            conn,
            "INSERT INTO sales(sale_date,total_amount,payment_type,customer_id,status) "
            "VALUES(?,?,?,?, 'confirmed')",
            (invoice_date.isoformat(), total, "cash" if paid >= total else "udhaar", customer_id),
            "sale_id",
        )
        conn.execute(
            "INSERT INTO sale_items(sale_id,product_id,quantity,unit_price) VALUES(?,?,?,?)",
            (sale_id, product_id, quantity, total / quantity),
        )
        if paid < total and customer_id is not None:
            conn.execute(
                "INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note,status,due_date) "
                "VALUES(?,'udhaar',?,?,?,'confirmed',?)",
                (customer_id, total - paid, invoice_date.isoformat(), f"Invoice #{invoice_id}",
                 (invoice_date + timedelta(days=DEFAULT_CREDIT_DAYS)).isoformat()),
            )
        conn.commit()
    return invoice_id


def invoicing_section():
    st.subheader("Invoice Generate")
    products = get_products()
    customers = get_customers()
    with st.form("invoice_form"):
        c1, c2 = st.columns(2)
        customer_options = {f"{c['name']} (#{c['customer_id']})": c for c in customers}
        customer_options["+ New customer"] = None
        customer_label = c1.selectbox("Customer", list(customer_options))
        selected_customer = customer_options[customer_label]
        if selected_customer is None:
            new_customer_name = c1.text_input("New customer name")
        else:
            new_customer_name = ""
        invoice_date = c2.date_input("Invoice date", value=date.today())
        if products:
            product_options = {p["name"]: p for p in products}
            product_label = st.selectbox("Product", list(product_options))
            selected_product = product_options[product_label]
            c3, c4, c5 = st.columns(3)
            quantity = c3.number_input("Quantity", min_value=0.1, value=1.0, step=1.0)
            unit_price = c4.number_input("Unit price", min_value=0.0,
                                         value=float(selected_product["sale_price"]), step=10.0,
                                         key=f"invoice_price_{selected_product['product_id']}")
            discount = c5.number_input("Discount (PKR)", min_value=0.0, step=10.0)
            paid = st.number_input("Amount paid (PKR)", min_value=0.0, step=100.0)
            note = st.text_input("Invoice note", placeholder="Optional")
        else:
            st.warning("Invoice banane se pehle Inventory mein product add karein.")
            selected_product = quantity = unit_price = discount = paid = None
            note = ""
        submitted = st.form_submit_button("Create invoice", type="primary")

    if submitted:
        customer_name = selected_customer["name"] if selected_customer else new_customer_name.strip()
        if not selected_customer and not customer_name:
            st.error("Customer ka naam likhein.")
        elif selected_product is None:
            st.error("Pehle ek product add karein.")
        elif quantity > selected_product["stock_qty"]:
            st.error(f"Sirf {selected_product['stock_qty']:g} {selected_product['unit']} stock available hai.")
        elif discount > quantity * unit_price:
            st.error("Discount subtotal se zyada nahi ho sakta.")
        elif paid > quantity * unit_price - discount:
            st.error("Paid amount invoice total se zyada nahi ho sakta.")
        else:
            try:
                invoice_id = create_invoice(
                    invoice_date,
                    selected_customer["customer_id"] if selected_customer else None,
                    customer_name,
                    selected_product["product_id"],
                    quantity,
                    unit_price,
                    discount,
                    paid,
                    note,
                )
            except ValueError as error:
                st.error(str(error))
            else:
                st.session_state.invoice_created_id = invoice_id
                st.rerun()

    invoices = query_df(
        'SELECT invoice_id AS "ID", invoice_date AS "Date", customer_name AS "Customer", '
        'total AS "Total", paid AS "Paid" FROM invoices WHERE status=\'confirmed\' ORDER BY invoice_id DESC'
    )
    if invoices.empty:
        st.info("Abhi koi invoice nahi bani.")
        return
    st.markdown("**Saved invoices**")
    st.dataframe(invoices, width="stretch", hide_index=True)
    invoice_options = {
        f"#{int(row['ID'])} · {row['Customer']} · {row['Date']}": int(row["ID"])
        for row in invoices.to_dict("records")
    }
    selected_invoice_id = st.selectbox("Download an invoice", list(invoice_options), key="invoice_history")
    invoice = query(
        "SELECT invoice_id,invoice_date,customer_name,subtotal,discount,total,paid,note "
        "FROM invoices WHERE invoice_id=? AND status='confirmed'",
        (invoice_options[selected_invoice_id],),
    )[0]
    invoice_items = query(
        "SELECT product_name,quantity,unit_price FROM invoice_items WHERE invoice_id=? ORDER BY item_id",
        (invoice["invoice_id"],),
    )
    pdf = invoice_pdf(
        invoice["invoice_id"], invoice["customer_name"], invoice["invoice_date"],
        [{"name": item["product_name"], "qty": item["quantity"], "price": item["unit_price"]}
         for item in invoice_items],
        invoice["subtotal"], invoice["discount"], invoice["total"], invoice["paid"], invoice["note"],
    )
    st.download_button(
        f"Download Invoice #{invoice['invoice_id']} PDF",
        pdf,
        file_name=f"invoice_{invoice['invoice_id']}.pdf",
        mime="application/pdf",
        key=f"download_invoice_{invoice['invoice_id']}",
    )


def invoice_tab():
    if "Invoice Generate" in selected_shop_features():
        invoicing_section()
    else:
        st.info("Invoice Generate feature account setup mein select nahi ki gayi.")


def records_tab():
    t_ud, t_inv, t_staff, t_supplier, t_tx, t_quick = st.tabs(
        ["Udhaar khata", "Inventory", "Staff", "Suppliers", "Transactions", "Quick entry"]
    )
    enabled_features = selected_shop_features()
    with t_ud:
        if "Khata Book" in enabled_features:
            udhaar_section()
        else:
            st.info("Khata Book feature account setup mein select nahi ki gayi.")
    with t_inv:
        if "Stock Management" not in enabled_features:
            st.info("Stock Management feature account setup mein select nahi ki gayi.")
        else:
            df = inventory_df()
            st.dataframe(df, width="stretch", hide_index=True)
            csv_button("Export Inventory CSV", df, "inventory.csv")
            names = [p["name"] for p in get_products()]
            if names:
                with st.form("stock_form", clear_on_submit=True):
                    st.subheader("Add stock")
                    c1, c2 = st.columns(2)
                    prod = c1.selectbox("Product", names)
                    qty = c2.number_input("Quantity to add", min_value=1.0, step=1.0)
                    if st.form_submit_button("Preview stock update"):
                        p = [x for x in get_products() if x["name"] == prod][0]
                        st.session_state.pending = {
                            "action": {"type": "stock_add", "product_id": p["product_id"], "qty": qty,
                                       "summary": f"Stock added: {qty:g} {p['unit']} {prod}"},
                            "preview": f"Stock update: {prod} {p['stock_qty']:g} to {p['stock_qty'] + qty:g} {p['unit']}.",
                            "raw": "Manual entry: add stock", "agents": ["Inventory Intelligence"]}
                        st.rerun()
            with st.form("product_form", clear_on_submit=True):
                st.subheader("Add or update a product")
                c1, c2 = st.columns(2)
                name = c1.text_input("Product name")
                aliases = c2.text_input("Other names (comma separated)", placeholder="tel, cooking oil")
                c3, c4, c5, c6 = st.columns(4)
                stock = c3.number_input("Stock", min_value=0.0, step=1.0)
                minimum = c4.number_input("Minimum stock", min_value=0.0, step=1.0)
                cost = c5.number_input("Cost price", min_value=0.0, step=1.0)
                price = c6.number_input("Sale price", min_value=0.0, step=1.0)
                if st.form_submit_button("Save product") and name.strip():
                    with closing(connect()) as conn:
                        conn.execute(
                            "INSERT INTO products(name,aliases,stock_qty,min_stock,cost_price,sale_price) VALUES(?,?,?,?,?,?) "
                            "ON CONFLICT(name) DO UPDATE SET aliases=excluded.aliases, stock_qty=excluded.stock_qty, "
                            "min_stock=excluded.min_stock, cost_price=excluded.cost_price, sale_price=excluded.sale_price",
                            (name.strip(), aliases.strip(), stock, minimum, cost, price))
                        conn.commit()
                    st.rerun()
    with t_staff:
        if "Staff Management" in enabled_features:
            staff_section()
        else:
            st.info("Staff Management feature account setup mein select nahi ki gayi.")
    with t_supplier:
        if "Supplier Ledger" in enabled_features:
            supplier_section()
        else:
            st.info("Supplier Ledger feature account setup mein select nahi ki gayi.")
    with t_tx:
        df = ledger_df()
        st.dataframe(df, width="stretch", hide_index=True)
        csv_button("Export Transactions CSV", df, "transactions.csv")
        with st.expander("Audit log"):
            st.dataframe(query_df('SELECT timestamp AS "Time", agent_used AS "Agents", action_taken AS "Action", '
                                  'raw_input AS "Input", undone AS "Undone" FROM audit_logs ORDER BY log_id DESC'),
                         width="stretch", hide_index=True)
    with t_quick:
        with st.form("expense_form", clear_on_submit=True):
            st.subheader("Quick entry: expense")
            c1, c2 = st.columns(2)
            cat = c1.selectbox("Category", EXPENSE_CATEGORIES)
            amt = c2.number_input("Amount (PKR)", min_value=0.0, step=100.0)
            note = st.text_input("Note")
            if st.form_submit_button("Preview expense") and amt > 0:
                st.session_state.pending = {
                    "action": {"type": "expense", "amount": amt, "category": cat, "note": note,
                               "summary": f"Expense {cat}: {money(amt)}"},
                    "preview": f"Expense preview: {cat} {money(amt)}.", "raw": "Manual entry: expense",
                    "agents": ["Business Manager"]}
                st.rerun()


def about_tab():
    t1, t2, t3, t4, t5 = st.tabs(["About and problem", "AI agents", "Workflow", "Database", "Technology"])
    with t1:
        st.subheader("Har Dukaan Ka Digital Dimagh")
        st.write("DukaanSaathi AI is a chat-first business and inventory assistant for small Pakistani retailers. "
                 "Shopkeepers describe what happened in English, Urdu or Roman Urdu instead of filling forms or "
                 "keeping handwritten registers. Every database change is previewed, confirmed and can be undone.")
        st.markdown("**Problems it solves**\n- Disorganised manual records\n- Inventory blind spots\n"
                    "- Udhaar confusion and forgotten repayments\n- Guesswork purchasing with a tight budget")
    with t2:
        st.markdown("**LangGraph coordinator:** classifies intent, asks tap-to-clarify questions when a name is "
                    "ambiguous, routes to the right agent and combines the reply.\n\n"
                    "**Business Manager:** resolves customers and products; records sales, expenses, udhaar and "
                    "repayments; reads exact ledger facts.\n\n"
                    "**Inventory Intelligence:** compares stock with minimum levels and recent sales speed.\n\n"
                    "**AI Business Advisor:** ranks restocking by urgency, margin and cash budget.\n\n"
                    "**Zero-LLM-math guardrail:** totals, stock, balances and budget plans are computed in "
                    "Python and SQL. The language model only extracts intent and explains.")
    with t3:
        st.graphviz_chart("""digraph G { rankdir=TB; node [shape=box, style=rounded, fontname=Helvetica];
        A [label="Shopkeeper message or quick action"]; B [label="Intent extraction\\n(Groq + Pydantic, or rules)"];
        C [label="Entity matching (RapidFuzz)\\nask to clarify if ambiguous"]; D [label="LangGraph coordinator"];
        E [label="Business Manager"]; F [label="Inventory Intelligence"]; G [label="AI Business Advisor"];
        H [label="Preview, then Confirm or Cancel"];         I [label="Supabase shop schema or local SQLite\\nlive dashboard, Undo latest"];
        A -> B -> C -> D; D -> E; D -> F; D -> G; E -> H; H -> I; F -> I [style=dashed]; G -> I [style=dashed]; }""")
    with t4:
        st.markdown("Tables: `products`, `customers`, `sales`, `sale_items`, `expenses`, `credit_transactions` and "
                    "`audit_logs`. Sales, expenses and credit transactions carry a `status` (confirmed or reverted), "
                    "so Undo never deletes history.\n\n"
                    "With `DATABASE_URL`, account data is stored in PostgreSQL and each shop uses an isolated "
                    "`shop_<id>` schema for its business records. Without it, each shop uses a local SQLite file, "
                    "which may be lost when Streamlit Community Cloud restarts.")
    with t5:
        st.markdown("Python, Streamlit, Supabase PostgreSQL, SQLite, Groq API, LangGraph, Pydantic, "
                    "RapidFuzz, Pandas and Plotly.")


def login_page():
    page_icon = APP_ICON_PATH if os.path.isfile(APP_ICON_PATH) else "🛍"
    st.set_page_config(page_title="Welcome | DukaanSaathi AI", page_icon=page_icon, layout="wide")
    inject_css()
    st.markdown(
        """
        <style>
        [data-testid="stAppViewContainer"] > .main { max-width: 1080px; margin: 0 auto; }
        [data-testid="stHeader"] { background: transparent; }
        .auth-hero {
            min-height: 440px; padding: 2.25rem; border-radius: 24px;
            background: linear-gradient(140deg, #0b1f3a, #193b66);
            color: #f8fafc; display: flex; flex-direction: column; justify-content: center;
            border-bottom: 4px solid #f36b0b;
            box-shadow: 0 18px 48px rgba(16, 40, 74, 0.18);
        }
        .auth-brand { font-size: 1.1rem; font-weight: 700; letter-spacing: 0.01em; }
        .auth-hero h1 {
            color: #ffffff; font-size: clamp(2rem, 4vw, 3.2rem); line-height: 1.12;
            letter-spacing: -0.035em; margin: 1.4rem 0 0.9rem;
        }
        .auth-hero p { color: #d8e2f0; font-size: 1.05rem; line-height: 1.6; }
        .auth-feature-grid {
            display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
            gap: 0.65rem; margin-top: 1.1rem;
        }
        .auth-feature {
            padding: 0.7rem 0.8rem; border: 1px solid rgba(255,255,255,0.2);
            border-radius: 12px; background: rgba(255,255,255,0.07); color: #f5f7fb;
            font-size: 0.92rem;
        }
        .auth-language-note { color: #ffd2ad; font-size: 0.9rem; margin-top: 1.35rem; }
        .signup-feature-grid {
            display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
            gap: 0.55rem; margin: 0.25rem 0 0.75rem;
        }
        .signup-feature {
            border: 1px solid #dfe6ef; border-left: 3px solid #f36b0b;
            border-radius: 10px; padding: 0.65rem;
            background: #fff; color: #10284a; font-size: 0.82rem; line-height: 1.35;
        }
        .signup-feature strong { display: block; margin-bottom: 0.18rem; }
        @media (max-width: 700px) {
            [data-testid="stAppViewContainer"] > .main .block-container {
                padding: 1.25rem 1rem 2rem;
            }
            [data-testid="stHorizontalBlock"] {
                flex-direction: column !important; gap: 1rem !important;
            }
            [data-testid="stHorizontalBlock"] > [data-testid="column"] {
                width: 100% !important; min-width: 100% !important; flex: 1 1 100% !important;
            }
            .auth-hero { min-height: auto; padding: 1.35rem; border-radius: 18px; }
            .auth-hero h1 { font-size: clamp(1.9rem, 8vw, 2.4rem); margin: 1rem 0 0.65rem; }
            .auth-hero p { font-size: 0.98rem; line-height: 1.5; }
            .auth-feature-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0.5rem; }
            .auth-feature { padding: 0.6rem; font-size: 0.84rem; }
            .signup-feature-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
            .auth-language-note { margin-top: 0.9rem; }
            [data-testid="stButton"] > button { min-height: 3rem; }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    if not auth_database_url():
        st.info(
            "Accounts and shop records are using local SQLite. On Streamlit Cloud, add DATABASE_URL "
            "to app Secrets so both persist after restarts."
        )

    auth_view = st.session_state.setdefault("auth_view", "welcome")
    hero_col, auth_col = st.columns([1.15, 0.85], gap="large")
    with hero_col:
        st.image(LOGO_HORIZONTAL_PATH, width=280)
        st.markdown(
            '<div class="auth-hero">'
            '<h1>Apni dukaan,<br>ab zyada smart.</h1>'
            '<p>Sales, stock aur udhaar ka hisaab — sab ek hi jagah, '
            'taake aap apni dukaan ko behtar chala sakein.</p>'
            '<div class="auth-feature-grid">'
            '<div class="auth-feature">📈 Sales &amp; expenses</div>'
            '<div class="auth-feature">📦 Stock alerts</div>'
            '<div class="auth-feature">🤝 Udhaar tracking</div>'
            '<div class="auth-feature">📊 Shop reports</div>'
            '<div class="auth-feature">🧾 Invoice generate</div>'
            '<div class="auth-feature">👥 Staff &amp; suppliers</div>'
            '</div>'
            '<div class="auth-language-note">English · Urdu · Roman Urdu</div>'
            '</div>',
            unsafe_allow_html=True,
        )

    with auth_col:
        if auth_view == "welcome":
            with st.container(border=True):
                st.image(LOGO_HORIZONTAL_PATH, width=220)
                st.markdown("## Welcome")
                st.caption("Apni shop ke workspace mein jaane ke liye log in karein, ya naya account banayein.")
                if st.button("Log in", type="primary", key="open_login", use_container_width=True):
                    st.session_state.auth_view = "login"
                    st.rerun()
                if st.button("Create shop account", key="open_signup", use_container_width=True):
                    st.session_state.auth_view = "signup"
                    st.rerun()
                st.divider()
                st.caption("Each account opens its own shop workspace.")
        elif auth_view == "login":
            if st.button("← Back to options", key="back_to_auth_options"):
                st.session_state.auth_view = "welcome"
                st.rerun()
            with st.container(border=True):
                st.image(LOGO_DARK_PATH, width=220)
                st.markdown("## Log in to your shop")
                with st.form("shopkeeper_login"):
                    username = st.text_input("Username", key="login_username")
                    password = st.text_input("Password", type="password", key="login_password")
                    submitted = st.form_submit_button("Log in", type="primary", use_container_width=True)
                if submitted:
                    account = authenticate_shopkeeper(username, password)
                    if account:
                        st.session_state.auth = account
                        st.session_state.messages = [{"role": "assistant", "content":
                            f"Assalam o Alaikum {account['name']}! {account['shop_name']} ke DukaanSaathi mein khush aamdeed."}]
                        st.session_state.pending = st.session_state.clarify = None
                        st.rerun()
                    else:
                        st.error("Username ya password galat hai.")
            st.caption("New to DukaanSaathi?")
            if st.button("Create an account", key="login_to_signup", use_container_width=True):
                st.session_state.auth_view = "signup"
                st.rerun()
        else:
            if st.button("← Back to options", key="back_to_auth_options"):
                st.session_state.auth_view = "welcome"
                st.rerun()
            with st.container(border=True):
                st.image(LOGO_DARK_PATH, width=220)
                st.markdown("## Create your shop account")
                with st.form("shopkeeper_register", clear_on_submit=True):
                    shop_name = st.text_input("Dukaan ka naam", key="signup_shop_name")
                    full_name = st.text_input("Aap ka naam", key="signup_full_name")
                    username = st.text_input("Username", key="signup_username")
                    password = st.text_input("Password", type="password", key="signup_password")
                    st.markdown("**Choose your shop features**")
                    st.markdown(
                        '<div class="signup-feature-grid">'
                        '<div class="signup-feature"><strong>📒 Khata Book</strong>Customers, udhaar, credit and repayments.</div>'
                        '<div class="signup-feature"><strong>📦 Stock Management</strong>Stock levels and low-stock alerts.</div>'
                        '<div class="signup-feature"><strong>🧾 Invoice Generate</strong>Professional PDF invoices.</div>'
                        '<div class="signup-feature"><strong>👥 Staff Management</strong>Attendance, salary and staff records.</div>'
                        '<div class="signup-feature"><strong>🚚 Supplier Ledger</strong>Supplier purchases and payments.</div>'
                        '<div class="signup-feature"><strong>📊 Sales Reports</strong>PDF-ready sales and shop reports.</div>'
                        '</div>',
                        unsafe_allow_html=True,
                    )
                    feature_options = [
                        "Khata Book",
                        "Stock Management",
                        "Invoice Generate",
                        "Staff Management",
                        "Supplier Ledger",
                        "Sales Reports",
                    ]
                    enabled_features = st.multiselect(
                        "Active features",
                        feature_options,
                        default=feature_options,
                        key="signup_features",
                        label_visibility="collapsed",
                    )
                    st.caption("Password kam az kam 6 characters ka hona chahiye.")
                    submitted = st.form_submit_button("Create account", type="primary", use_container_width=True)
                if submitted:
                    if not enabled_features:
                        st.error("Kam az kam ek feature select karein.")
                    else:
                        success, result = register_shopkeeper(
                            shop_name, full_name, username, password, enabled_features
                        )
                        if success:
                            account = authenticate_shopkeeper(username, password)
                            if account:
                                st.session_state.auth = account
                                st.session_state.messages = [{
                                    "role": "assistant",
                                    "content": f"Assalam o Alaikum {account['name']}! {account['shop_name']} ke DukaanSaathi mein khush aamdeed.",
                                }]
                                st.session_state.pending = st.session_state.clarify = None
                                st.rerun()
                            else:
                                st.error("Account save ho gaya, lekin login verify nahi ho saka. Login tab se dobara try karein.")
                        else:
                            st.error(result)
            st.caption("Already have an account?")
            if st.button("Log in instead", key="signup_to_login", use_container_width=True):
                st.session_state.auth_view = "login"
                st.rerun()


def main():
    try:
        init_auth_db()
    except InvalidAuthDatabaseUrl:
        st.set_page_config(page_title="Database setup | DukaanSaathi AI", page_icon="🛍", layout="centered")
        st.title("Invalid database URL")
        st.error("DATABASE_URL must be a complete PostgreSQL URI with a valid hostname.")
        st.markdown(
            "Copy the URI from your provider's **Session pooler** settings. Replace only the password "
            "placeholder; do not leave placeholders such as `[REGION]` or `[PROJECT_REF]`, and do not "
            "remove any hostname segments. URL-encode special characters in the password."
        )
        return
    except AuthDatabaseUnavailable:
        st.set_page_config(page_title="Database setup | DukaanSaathi AI", page_icon="🛍", layout="centered")
        st.title("Persistent database unavailable")
        st.error("DukaanSaathi cannot connect to the configured PostgreSQL database.")
        st.markdown(
            "In Streamlit Cloud, check **App settings → Secrets → `DATABASE_URL`**. "
            "Use the complete connection URI from your database provider, not a placeholder. "
            "For Supabase on Streamlit Cloud, try its **Session pooler** URI, verify the password, "
            "and require SSL (`sslmode=require`). Do not share the URI publicly."
        )
        return
    st.session_state.setdefault("auth", None)
    if st.session_state.auth is None:
        login_page()
        return

    page_icon = APP_ICON_PATH if os.path.isfile(APP_ICON_PATH) else "🛍"
    st.set_page_config(page_title="DukaanSaathi AI", page_icon=page_icon, layout="wide")
    try:
        init_db()
        sample_data_loaded = seed_demo_data()
    except ShopDatabaseUnavailable:
        st.title("Shop database unavailable")
        st.error("DukaanSaathi cannot connect to this shop's configured PostgreSQL database.")
        st.info("Check the Supabase `DATABASE_URL` secret and database availability, then reload the app.")
        return
    except ShopDatabaseMigrationError:
        st.title("Could not migrate shop records")
        st.error("Existing local shop records could not be copied to PostgreSQL. The original local database was not changed.")
        st.info("Check the app logs before retrying; do not delete the previous local database.")
        return
    inject_css()
    if sample_data_loaded:
        st.info(
            "Sample records were added to this shop from sample_shop.json. "
            "Replace or reset them before tracking real shop activity."
        )
    st.session_state.setdefault("messages", [{"role": "assistant", "content": WELCOME}])
    st.session_state.setdefault("page", "Chat")
    st.session_state.setdefault("cur_page", "Chat")
    st.session_state.setdefault("history", [])
    for key in ("pending", "clarify"):
        st.session_state.setdefault(key, None)
    page = st.session_state.page or st.session_state.cur_page

    with st.sidebar:
        st.image(LOGO_LIGHT_PATH, width=120)
        st.caption(
            f"{st.session_state.auth['shop_name']} · Logged in as {st.session_state.auth['name']}"
        )
        for index in range(0, len(PAGES), 2):
            nav_columns = st.columns(2, gap="small")
            for column, p in zip(nav_columns, PAGES[index:index + 2]):
                column.button(
                    f"{ICONS[p]}  {p}",
                    key=f"side_{p}",
                    on_click=set_page,
                    args=(p,),
                    width="stretch",
                    type="primary" if page == p else "secondary",
                )
        with st.expander("Shop features", expanded=True):
            enabled_features = sorted(selected_shop_features())
            feature_text = ", ".join(enabled_features) if enabled_features else "No features selected"
            st.markdown(
                f'<p class="sidebar-features">{escape(feature_text)}</p>',
                unsafe_allow_html=True,
            )
        st.divider()
        last = last_undoable()
        if st.button("↩ Undo latest change", disabled=last is None, width="stretch"):
            add_message("assistant", undo_latest())
            st.session_state.pending = st.session_state.clarify = None
            st.rerun()
        if last:
            st.caption("Latest: " + last["action_taken"])
        st.button("🧹 Clear chat", on_click=clear_chat, width="stretch")
        st.divider()
        st.caption("Language model: " + ("Groq connected" if llm_client() else "Rule-based mode (no GROQ_API_KEY)"))
        st.caption("Agent routing: " + ("LangGraph" if StateGraph else "Built-in router"))
        if not query("SELECT 1 FROM products LIMIT 1"):
            st.button("Load sample shop data", on_click=load_sample, key="side_load")
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_shop.json"), "rb") as sample_file:
            st.download_button(
                "Download sample data file",
                sample_file.read(),
                file_name="sample_shop.json",
                mime="application/json",
                width="stretch",
            )
        with st.expander("Reset data"):
            st.caption("This deletes all shop records, including invoices, staff and supplier history.")
            sure = st.checkbox("Yes, delete everything")
            if st.button("Reset and load sample data", disabled=not sure):
                reset_database(load_sample=True)
                st.session_state.pending = st.session_state.clarify = None
                st.rerun()
            if st.button("Reset to empty shop", disabled=not sure):
                reset_database(load_sample=False)
                st.session_state.pending = st.session_state.clarify = None
                st.rerun()

    prompt = st.chat_input("Masalan: Ali ko 3 oil udhaar diya") if page == "Chat" else None
    text = prompt or (st.session_state.pop("queued", None) if page == "Chat" else None)
    if text:
        handle_message(text)

    shop_name = escape(st.session_state.auth["shop_name"])
    with open(LOGO_LIGHT_PATH, "rb") as icon_file:
        brand_logo_url = "data:image/png;base64," + base64.b64encode(icon_file.read()).decode("ascii")
    st.markdown('<div class="brand"><div class="logo">'
                f'<img src="{brand_logo_url}" alt="DukaanSaathi app logo"></div><div><div class="t">DukaanSaathi AI</div>'
                f'<div class="s">{shop_name}</div></div></div>', unsafe_allow_html=True)
    render_pending()
    back_col, nav_col, logout_col = st.columns([1, 5, 1], vertical_alignment="center")
    back_col.button("← Back", on_click=go_back, disabled=not st.session_state.history, width="stretch")
    with nav_col:
        st.segmented_control("Menu", PAGES, key="page", on_change=nav_changed, selection_mode="single",
                             format_func=lambda p: f"{ICONS[p]} {p}", label_visibility="collapsed")
    with logout_col:
        if st.button("Logout", width="stretch", key="logout_right"):
            st.session_state.auth = None
            st.session_state.auth_view = "welcome"
            st.session_state.messages = []
            st.session_state.pending = st.session_state.clarify = None
            st.rerun()
    {"Dashboard": dashboard_tab, "Records": records_tab, "Reports": reports_tab,
     "Invoice": invoice_tab, "Chat": chat_tab, "About": about_tab}[page]()


if __name__ == "__main__":
    main()