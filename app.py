"""
DukaanSaathi AI - Har Dukaan Ka Digital Dimagh
Chat-first business and inventory assistant for small Pakistani shopkeepers.
Record sales, expenses, udhaar (credit) and stock in English, Urdu or Roman Urdu.

Run locally:  streamlit run app.py
"""
import calendar
import copy
import difflib
import hashlib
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
    from rapidfuzz import fuzz

    def ratio(a, b):
        return fuzz.ratio(a, b)
except ImportError:  # slower but dependency-free fuzzy matching
    def ratio(a, b):
        return difflib.SequenceMatcher(None, a, b).ratio() * 100

DB_PATH = os.getenv("DUKAAN_DB", "dukaansaathi.db")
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
    name TEXT UNIQUE NOT NULL,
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
"""
AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS shops(
    shop_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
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
RESET_TABLES = ("audit_logs", "credit_transactions", "sale_items", "sales", "expenses", "customers", "products")
EXPENSE_CATEGORIES = ["Shop supplies", "Transport", "Utility bill", "Rent", "Salary", "Other"]


# --------------------------------------------------------------------------
# Database helpers
# --------------------------------------------------------------------------
def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def query(sql, args=()):
    with closing(connect()) as conn:
        return conn.execute(sql, args).fetchall()


def query_df(sql, args=()):
    with closing(connect()) as conn:
        return pd.read_sql_query(sql, conn, params=args)


def init_db():
    with closing(connect()) as conn:
        conn.executescript(SCHEMA)
        for table, col, definition in MIGRATIONS:
            cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
        conn.commit()


class AuthDatabaseUnavailable(Exception):
    """The configured persistent authentication database could not be reached."""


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
                    "name TEXT NOT NULL, created_at TEXT NOT NULL)"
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


def register_shopkeeper(shop_name, full_name, username, password):
    username = username.strip().lower()
    if len(username) < 3:
        return False, "Username kam az kam 3 characters ka hona chahiye."
    if len(password) < 6:
        return False, "Password kam az kam 6 characters ka hona chahiye."
    if not shop_name.strip() or not full_name.strip():
        return False, "Shop aur aap ka naam darj karein."
    init_auth_db()
    salt, password_hash = hash_password(password)
    database_url = auth_database_url()
    if database_url:
        if psycopg is None:
            raise RuntimeError("DATABASE_URL requires psycopg; install the requirements.txt dependencies.")
        try:
            with psycopg.connect(database_url) as conn:
                shop = conn.execute(
                    "INSERT INTO shops(name,created_at) VALUES(%s,%s) RETURNING shop_id",
                    (shop_name.strip(), datetime.now().isoformat(timespec="seconds")),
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
                "INSERT INTO shops(name,created_at) VALUES(?,?)",
                (shop_name.strip(), datetime.now().isoformat(timespec="seconds")),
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
                "SELECT k.*, s.name AS shop_name FROM shopkeepers k "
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
            "SELECT k.*, s.name AS shop_name FROM shopkeepers k "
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


def seed_demo_data():
    """Load sample_shop.json into an empty database."""
    if query("SELECT 1 FROM products LIMIT 1"):
        return False
    data_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_shop.json")
    try:
        with open(data_path, "r", encoding="utf-8") as source:
            data = json.load(source)
    except (OSError, json.JSONDecodeError):
        st.error("sample_shop.json file nahi mili ya valid nahi hai.")
        return False

    with closing(connect()) as conn:
        conn.executemany(
            "INSERT INTO products(name,aliases,category,unit,stock_qty,min_stock,cost_price,sale_price)"
            " VALUES(?,?,?,?,?,?,?,?)",
            [(p["name"], p["aliases"], p["category"], p["unit"], p["stock_qty"], p["min_stock"],
              p["cost_price"], p["sale_price"]) for p in data["products"]],
        )
        for customer in data["customers"]:
            cur = conn.execute(
                "INSERT INTO customers(name,phone) VALUES(?,?)",
                (customer["name"], customer.get("phone", "")),
            )
            taken = (date.today() - timedelta(days=customer["taken_days_ago"])).isoformat()
            due = (date.today() + timedelta(days=customer["due_days_from_today"])).isoformat()
            conn.execute("INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note,due_date) "
                         "VALUES(?,?,?,?,?,?)",
                         (cur.lastrowid, "udhaar", customer["udhaar_amount"], taken,
                          "Sample udhaar", due))
            if customer.get("paid_amount", 0):
                conn.execute("INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note) VALUES(?,?,?,?,?)",
                             (cur.lastrowid, "payment", customer["paid_amount"], today(), "Part payment"))
        prices = {
            r["name"]: (r["product_id"], r["sale_price"])
            for r in conn.execute("SELECT product_id,name,sale_price FROM products")
        }
        for sale in data["sales"]:
            d = (date.today() - timedelta(days=sale["days_ago"])).isoformat()
            lines = [(prices[name][0], qty, prices[name][1])
                     for name, qty in sale["items"].items() if name in prices]
            if lines:
                cur = conn.execute(
                    "INSERT INTO sales(sale_date,total_amount,payment_type) VALUES(?,?,?)",
                    (d, sum(qty * price for _, qty, price in lines), "cash"),
                )
                conn.executemany("INSERT INTO sale_items(sale_id,product_id,quantity,unit_price) VALUES(?,?,?,?)",
                                 [(cur.lastrowid, pid, q, pr) for pid, q, pr in lines])
        for expense in data["expenses"]:
            d = (date.today() - timedelta(days=expense["days_ago"])).isoformat()
            conn.execute(
                "INSERT INTO expenses(expense_date,category,amount,note,status) VALUES(?,?,?,?,?)",
                (d, expense["category"], expense["amount"], expense.get("note", "Sample data"), "confirmed"),
            )
        conn.commit()
    return True


def reset_database(load_sample=True):
    """Delete ALL records, then optionally reload the sample shop."""
    with closing(connect()) as conn:
        for table in RESET_TABLES:
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM sqlite_sequence")
        conn.commit()
    return seed_demo_data() if load_sample else False


def get_products():
    return query("SELECT * FROM products ORDER BY name")


def get_customers():
    return query("SELECT * FROM customers ORDER BY name")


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
        "SELECT c.name AS Customer, c.phone AS Phone, "
        "COALESCE(SUM(CASE WHEN t.type='udhaar' THEN t.amount ELSE -t.amount END),0) AS Balance "
        "FROM customers c LEFT JOIN credit_transactions t "
        "ON t.customer_id=c.customer_id AND t.status='confirmed' GROUP BY c.customer_id ORDER BY Balance DESC")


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
                conn.execute("INSERT OR IGNORE INTO customers(name) VALUES(?)", (action["customer_new"],))
                cust_id = conn.execute("SELECT customer_id FROM customers WHERE lower(name)=lower(?)",
                                       (action["customer_new"],)).fetchone()["customer_id"]
            cur = conn.execute("INSERT INTO sales(sale_date,total_amount,payment_type,customer_id) VALUES(?,?,?,?)",
                               (today(), action["total"], action["payment"], cust_id))
            sale_id, credit_id, lines = cur.lastrowid, None, []
            for it in action["items"]:
                conn.execute("INSERT INTO sale_items(sale_id,product_id,quantity,unit_price) VALUES(?,?,?,?)",
                             (sale_id, it["product_id"], it["qty"], it["price"]))
                conn.execute("UPDATE products SET stock_qty=MAX(stock_qty-?,0) WHERE product_id=?",
                             (it["qty"], it["product_id"]))
                lines.append([it["product_id"], it["qty"]])
            if action["payment"] == "udhaar":
                credit_id = conn.execute(
                    "INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note,due_date) VALUES(?,?,?,?,?,?)",
                    (cust_id, "udhaar", action["total"], today(), f"Sale #{sale_id}", action.get("due_date"))).lastrowid
            audit(conn, raw, agents, action["summary"], sale_id, "sale",
                  {"sale_id": sale_id, "credit_id": credit_id, "items": lines})
        elif kind == "expense":
            eid = conn.execute("INSERT INTO expenses(expense_date,category,amount,note) VALUES(?,?,?,?)",
                               (today(), action["category"], action["amount"], action.get("note", raw))).lastrowid
            audit(conn, raw, agents, action["summary"], eid, "expense", {"expense_id": eid})
        elif kind == "payment":
            tid = conn.execute(
                "INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note,applies_to) VALUES(?,?,?,?,?,?)",
                (action["customer_id"], "payment", action["amount"], today(), "Payment received",
                 action.get("applies_to"))).lastrowid
            audit(conn, raw, agents, action["summary"], tid, "payment", {"txn_id": tid})
        elif kind == "udhaar_add":
            cust_id = action.get("customer_id")
            if not cust_id:
                conn.execute("INSERT OR IGNORE INTO customers(name) VALUES(?)", (action["customer_new"],))
                cust_id = conn.execute("SELECT customer_id FROM customers WHERE lower(name)=lower(?)",
                                       (action["customer_new"],)).fetchone()["customer_id"]
            tid = conn.execute(
                "INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note,due_date) VALUES(?,?,?,?,?,?)",
                (cust_id, "udhaar", action["amount"], action["txn_date"], action.get("note", ""),
                 action.get("due_date"))).lastrowid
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
            conn.execute("UPDATE products SET stock_qty=MAX(stock_qty-?,0) WHERE product_id=?",
                         (pl["qty"], pl["product_id"]))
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
        opts.append({"label": f"{c['name']} (udhaar {money(customer_balance(cid))})", "value": cid})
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
        "SELECT s.sale_date AS Date, 'Sale (' || s.payment_type || ')' AS Type, COALESCE(c.name,'') AS Customer, "
        "s.total_amount AS Amount, s.status AS Status, s.sale_id AS Ref FROM sales s "
        "LEFT JOIN customers c ON c.customer_id=s.customer_id "
        "UNION ALL SELECT expense_date, 'Expense: ' || category, '', amount, status, expense_id FROM expenses "
        "UNION ALL SELECT t.txn_date, 'Repayment', c.name, t.amount, t.status, t.transaction_id "
        "FROM credit_transactions t JOIN customers c ON c.customer_id=t.customer_id WHERE t.type='payment' "
        "UNION ALL SELECT t.txn_date, 'Udhaar given', c.name, t.amount, t.status, t.transaction_id "
        "FROM credit_transactions t JOIN customers c ON c.customer_id=t.customer_id "
        "WHERE t.type='udhaar' AND t.note NOT LIKE 'Sale #%' "
        "ORDER BY Date DESC, Ref DESC")


def inventory_df():
    return query_df("SELECT name AS Product, aliases AS Aliases, unit AS Unit, stock_qty AS Stock, min_stock AS Minimum, "
                    "cost_price AS Cost, sale_price AS Price FROM products ORDER BY name")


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


PAGES = ["Chat", "Dashboard", "Reports", "Records", "About"]
ICONS = {"Chat": "💬", "Dashboard": "📊", "Reports": "📄", "Records": "📒", "About": "ℹ️"}
WELCOME = ("Assalam o Alaikum! Aap Roman Urdu ya English mein likh sakte hain.\n\nTry: 'Ali ko 3 oil udhaar diya', "
           "'Sara ne 500 diye', '2000 ka expense', 'oil stock kitna hai?', "
           "'kis product ki sale zyada hai aur kya stock karun?'")
MAX_VISIBLE_MESSAGES = 40

CSS = """
<style>
.block-container{padding-top:4.6rem;max-width:1200px}
footer{visibility:hidden}
.brand{display:flex;align-items:center;gap:14px;background:linear-gradient(110deg,#0b6241,#14825a);
 color:#fff;padding:16px 20px;border-radius:16px;margin-bottom:14px}
.brand .logo{font-size:20px;font-weight:800;letter-spacing:.5px;background:#ffffff26;border-radius:12px;width:48px;height:48px;
 display:grid;place-items:center;flex:none}
.brand .t{font-size:1.45rem;font-weight:800;line-height:1.3}
.brand .s{opacity:.9;font-size:.85rem;margin-top:2px;line-height:1.3}
[data-testid="stMetric"]{border:1px solid rgba(128,128,128,.25);border-radius:14px;padding:12px 14px;
 background:rgba(27,152,101,.07)}
div.stButton>button,div.stDownloadButton>button,div.stLinkButton>a{border-radius:10px;font-weight:600}
[data-testid="stChatMessage"]{border-radius:14px}
@media(max-width:640px){.brand .t{font-size:1.15rem}.block-container{padding-top:4.2rem;padding-left:.8rem;padding-right:.8rem}}
</style>
"""


def inject_css():
    st.markdown(CSS, unsafe_allow_html=True)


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
    seed_demo_data()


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
        "SELECT sale_date AS Date, SUM(total_amount) AS Sales FROM sales "
        "WHERE sale_date>=? AND status='confirmed' GROUP BY sale_date", (since,)
    )
    expense_df = query_df(
        "SELECT expense_date AS Date, SUM(amount) AS Expenses FROM expenses "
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
        "SELECT s.sale_date AS Date, s.sale_id AS Sale, s.payment_type AS Payment, "
        "COALESCE(c.name,'') AS Customer, s.total_amount AS Amount "
        "FROM sales s LEFT JOIN customers c ON c.customer_id=s.customer_id "
        "WHERE s.status='confirmed' AND s.sale_date BETWEEN ? AND ? ORDER BY s.sale_date,s.sale_id",
        (start_text, end_text),
    )
    product_sales = query_df(
        "SELECT p.name AS Product, p.unit AS Unit, SUM(si.quantity) AS Quantity, "
        "SUM(si.quantity*si.unit_price) AS Sales, "
        "SUM(si.quantity*(si.unit_price-p.cost_price)) AS EstimatedGrossProfit "
        "FROM sale_items si JOIN sales s ON s.sale_id=si.sale_id "
        "JOIN products p ON p.product_id=si.product_id "
        "WHERE s.status='confirmed' AND s.sale_date BETWEEN ? AND ? "
        "GROUP BY p.product_id ORDER BY Quantity DESC, Sales DESC",
        (start_text, end_text),
    )
    expenses = query_df(
        "SELECT expense_date AS Date, category AS Category, note AS Note, amount AS Amount "
        "FROM expenses WHERE status='confirmed' AND expense_date BETWEEN ? AND ? "
        "ORDER BY expense_date,expense_id",
        (start_text, end_text),
    )
    expense_categories = query_df(
        "SELECT category AS Category, SUM(amount) AS Amount FROM expenses "
        "WHERE status='confirmed' AND expense_date BETWEEN ? AND ? "
        "GROUP BY category ORDER BY Amount DESC",
        (start_text, end_text),
    )
    udhaar = query_df(
        "SELECT t.txn_date AS Date, CASE WHEN t.type='udhaar' THEN 'Udhaar given' ELSE 'Repayment' END AS Type, "
        "c.name AS Customer, t.amount AS Amount, t.note AS Note "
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


def reports_tab():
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
        names = [c["name"] for c in get_customers()]
        who = st.selectbox("Customer", names + ["+ New customer"], key="ud_who")
        new_name = st.text_input("New customer name", key="ud_new").strip().title() if who == "+ New customer" else ""
        c1, c2, c3 = st.columns(3)
        amt = c1.number_input("Amount (PKR)", min_value=0.0, step=100.0, key="ud_amt")
        taken = c2.date_input("Date taken", value=date.today(), key="ud_taken")
        due = c3.date_input("Return by", value=date.today() + timedelta(days=DEFAULT_CREDIT_DAYS), key="ud_due")
        note = st.text_input("Note (optional)", key="ud_note", placeholder="e.g. ration, shaadi ka saman")
        if st.button("Preview udhaar entry", type="primary", key="ud_add_btn"):
            name = new_name if who == "+ New customer" else who
            if not name:
                st.error("Customer ka naam likhein.")
            elif amt <= 0:
                st.error("Amount zero se zyada hona chahiye.")
            elif due < taken:
                st.error("Return date, taken date se pehle nahi ho sakti.")
            else:
                existing = find_customer_exact(name)
                stage({"type": "udhaar_add", "customer_id": existing["customer_id"] if existing else None,
                       "customer_new": name, "amount": amt, "txn_date": taken.isoformat(), "due_date": due.isoformat(),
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

    with st.expander("Customer balances and WhatsApp reminders"):
        bal = balances_df()
        if bal.empty:
            st.info("Abhi koi customer nahi hai.")
        else:
            st.dataframe(bal, width="stretch", hide_index=True)
            who = st.selectbox("Customer", bal["Customer"], key="wa_who")
            row = bal[bal["Customer"] == who].iloc[0]
            with st.form("phone_form"):
                phone = st.text_input("WhatsApp number (e.g. 0300 1234567)", value=row["Phone"] or "")
                if st.form_submit_button("Save number"):
                    with closing(connect()) as conn:
                        conn.execute("UPDATE customers SET phone=? WHERE name=?", (phone.strip(), who))
                        conn.commit()
                    st.rerun()
            if row["Balance"] > 0:
                msg = (f"Assalam o Alaikum {who}, aap ka {money(row['Balance'])} udhaar baqi hai. "
                       "Jab suhoolat ho ada kar dein. Shukriya!")
                st.code(msg, language=None)
                st.link_button("Open WhatsApp reminder", whatsapp_link(row["Phone"], msg))


def find_customer_exact(name):
    rows = query("SELECT * FROM customers WHERE lower(name)=lower(?)", (name,))
    return rows[0] if rows else None


def records_tab():
    t_ud, t_inv, t_tx, t_quick = st.tabs(["Udhaar khata", "Inventory", "Transactions", "Quick entry"])
    with t_ud:
        udhaar_section()
    with t_inv:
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
    with t_tx:
        df = ledger_df()
        st.dataframe(df, width="stretch", hide_index=True)
        csv_button("Export Transactions CSV", df, "transactions.csv")
        with st.expander("Audit log"):
            st.dataframe(query_df("SELECT timestamp AS Time, agent_used AS Agents, action_taken AS Action, "
                                  "raw_input AS Input, undone AS Undone FROM audit_logs ORDER BY log_id DESC"),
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
        H [label="Preview, then Confirm or Cancel"]; I [label="SQLite + audit log\\nlive dashboard, Undo latest"];
        A -> B -> C -> D; D -> E; D -> F; D -> G; E -> H; H -> I; F -> I [style=dashed]; G -> I [style=dashed]; }""")
    with t4:
        st.markdown("Tables: `products`, `customers`, `sales`, `sale_items`, `expenses`, `credit_transactions` and "
                    "`audit_logs`. Sales, expenses and credit transactions carry a `status` (confirmed or reverted), "
                    "so Undo never deletes history.\n\n"
                    "**Persistence note:** local SQLite is for development and demos. Streamlit Community Cloud storage "
                    "is temporary, so production should use a hosted database such as Supabase PostgreSQL or Turso.")
    with t5:
        st.markdown("Python, Streamlit, Groq API, LangGraph, Pydantic, RapidFuzz, SQLite, Pandas, Plotly. "
                    "Planned: scikit-learn demand forecasting, Supabase or Turso, user authentication.")


def login_page():
    st.set_page_config(page_title="Welcome | DukaanSaathi AI", page_icon="🛍", layout="wide")
    st.markdown(
        """
        <style>
        [data-testid="stAppViewContainer"] > .main { max-width: 1080px; margin: 0 auto; }
        [data-testid="stHeader"] { background: transparent; }
        .auth-hero {
            min-height: 440px; padding: 2.25rem; border-radius: 24px;
            background: linear-gradient(140deg, #0f766e, #134e4a);
            color: #f8fafc; display: flex; flex-direction: column; justify-content: center;
            box-shadow: 0 18px 48px rgba(15, 118, 110, 0.18);
        }
        .auth-brand { font-size: 1.1rem; font-weight: 700; letter-spacing: 0.01em; }
        .auth-hero h1 {
            color: #ffffff; font-size: clamp(2rem, 4vw, 3.2rem); line-height: 1.12;
            letter-spacing: -0.035em; margin: 1.4rem 0 0.9rem;
        }
        .auth-hero p { color: #d1fae5; font-size: 1.05rem; line-height: 1.6; }
        .auth-feature-grid {
            display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
            gap: 0.65rem; margin-top: 1.1rem;
        }
        .auth-feature {
            padding: 0.7rem 0.8rem; border: 1px solid rgba(255,255,255,0.18);
            border-radius: 12px; background: rgba(255,255,255,0.08); color: #f0fdfa;
            font-size: 0.92rem;
        }
        .auth-language-note { color: #ccfbf1; font-size: 0.9rem; margin-top: 1.35rem; }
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
            .auth-language-note { margin-top: 0.9rem; }
            [data-testid="stButton"] > button { min-height: 3rem; }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    if not auth_database_url():
        st.info(
            "Account storage is using local SQLite. On Streamlit Cloud, add DATABASE_URL "
            "to app Secrets so signups persist after restarts."
        )

    auth_view = st.session_state.setdefault("auth_view", "welcome")
    hero_col, auth_col = st.columns([1.15, 0.85], gap="large")
    with hero_col:
        st.markdown(
            '<div class="auth-hero">'
            '<div class="auth-brand">🛍 DukaanSaathi AI</div>'
            '<h1>Apni dukaan,<br>ab zyada smart.</h1>'
            '<p>Sales, stock aur udhaar ka hisaab — sab ek hi jagah, '
            'taake aap apni dukaan ko behtar chala sakein.</p>'
            '<div class="auth-feature-grid">'
            '<div class="auth-feature">📈 Sales &amp; expenses</div>'
            '<div class="auth-feature">📦 Stock alerts</div>'
            '<div class="auth-feature">🤝 Udhaar tracking</div>'
            '<div class="auth-feature">📊 Shop reports</div>'
            '</div>'
            '<div class="auth-language-note">English · Urdu · Roman Urdu</div>'
            '</div>',
            unsafe_allow_html=True,
        )

    with auth_col:
        if auth_view == "welcome":
            with st.container(border=True):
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
                st.markdown("## Create your shop account")
                with st.form("shopkeeper_register", clear_on_submit=True):
                    shop_name = st.text_input("Dukaan ka naam", key="signup_shop_name")
                    full_name = st.text_input("Aap ka naam", key="signup_full_name")
                    username = st.text_input("Username", key="signup_username")
                    password = st.text_input("Password", type="password", key="signup_password")
                    st.caption("Password kam az kam 6 characters ka hona chahiye.")
                    submitted = st.form_submit_button("Create account", type="primary", use_container_width=True)
                if submitted:
                    success, result = register_shopkeeper(shop_name, full_name, username, password)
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

    global DB_PATH
    DB_PATH = shop_database_path(st.session_state.auth["shop_id"])

    st.set_page_config(page_title="DukaanSaathi AI", page_icon="🛍", layout="wide")
    init_db()
    inject_css()
    st.session_state.setdefault("messages", [{"role": "assistant", "content": WELCOME}])
    st.session_state.setdefault("page", "Chat")
    st.session_state.setdefault("cur_page", "Chat")
    st.session_state.setdefault("history", [])
    for key in ("pending", "clarify"):
        st.session_state.setdefault(key, None)
    page = st.session_state.page or st.session_state.cur_page

    with st.sidebar:
        st.markdown("### 🛍 DukaanSaathi AI")
        st.caption(st.session_state.auth["shop_name"])
        st.caption(f"Logged in: {st.session_state.auth['name']}")
        if st.button("Logout", width="stretch"):
            st.session_state.auth = None
            st.session_state.auth_view = "welcome"
            st.session_state.messages = []
            st.session_state.pending = st.session_state.clarify = None
            st.rerun()
        st.divider()
        for p in PAGES:
            st.button(f"{ICONS[p]}  {p}", key=f"side_{p}", on_click=set_page, args=(p,), width="stretch",
                      type="primary" if page == p else "secondary")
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
            st.caption("This deletes every product, sale, expense and customer record.")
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
    st.markdown('<div class="brand"><div class="logo">DS</div><div><div class="t">DukaanSaathi AI</div>'
                f'<div class="s">{shop_name}</div></div></div>', unsafe_allow_html=True)
    render_pending()
    back_col, nav_col = st.columns([1, 6], vertical_alignment="center")
    back_col.button("← Back", on_click=go_back, disabled=not st.session_state.history, width="stretch")
    with nav_col:
        st.segmented_control("Menu", PAGES, key="page", on_change=nav_changed, selection_mode="single",
                             format_func=lambda p: f"{ICONS[p]} {p}", label_visibility="collapsed")
    {"Chat": chat_tab, "Dashboard": dashboard_tab, "Reports": reports_tab,
     "Records": records_tab, "About": about_tab}[page]()


if __name__ == "__main__":
    main()