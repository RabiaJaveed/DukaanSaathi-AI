"""
DukaanSaathi AI - Har Dukaan Ka Digital Dimagh
An agentic AI assistant that helps small shopkeepers manage sales, expenses,
inventory and udhaar (customer credit) by chatting in English, Urdu or Roman Urdu.

Run locally:  streamlit run app.py
"""
import json
import os
import random
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from typing import TypedDict

import pandas as pd
import plotly.express as px
import streamlit as st

try:
    from groq import Groq
except ImportError:  # the app still works with the built-in rule-based parser
    Groq = None

try:
    from langgraph.graph import END, StateGraph
except ImportError:  # the app falls back to a plain Python router
    StateGraph = None

DB_PATH = os.getenv("DUKAAN_DB", "dukaansaathi.db")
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
    customer_id INTEGER REFERENCES customers(customer_id)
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
    category TEXT DEFAULT 'General',
    amount REAL NOT NULL,
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS credit_transactions(
    transaction_id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL REFERENCES customers(customer_id),
    type TEXT NOT NULL CHECK(type IN ('udhaar','payment')),
    amount REAL NOT NULL,
    txn_date TEXT NOT NULL,
    note TEXT DEFAULT ''
);
"""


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
        conn.commit()


def money(n):
    return f"Rs. {float(n):,.0f}"


def today():
    return date.today().isoformat()


def seed_demo_data():
    """Fill an empty database with a small sample shop (for demos and testing)."""
    if query("SELECT 1 FROM products LIMIT 1"):
        return False
    products = [
        ("Cooking Oil", "oil,tel,cooking oil", "Grocery", "pcs", 4, 10, 450, 500),
        ("Sugar", "sugar,cheeni,chini", "Grocery", "kg", 35, 15, 130, 150),
        ("Tea Packs", "tea,chai,tea pack", "Grocery", "pcs", 6, 12, 350, 400),
        ("Rice", "rice,chawal", "Grocery", "kg", 50, 15, 210, 250),
        ("Flour", "atta,flour,aata", "Grocery", "kg", 28, 20, 95, 110),
    ]
    rng = random.Random(7)
    with closing(connect()) as conn:
        conn.executemany(
            "INSERT INTO products(name,aliases,category,unit,stock_qty,min_stock,cost_price,sale_price)"
            " VALUES(?,?,?,?,?,?,?,?)",
            products,
        )
        for name, balance in (("Ali", 1200), ("Sara", 800)):
            cur = conn.execute("INSERT INTO customers(name) VALUES(?)", (name,))
            conn.execute(
                "INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note) VALUES(?,?,?,?,?)",
                (cur.lastrowid, "udhaar", balance, today(), "Opening balance"),
            )
        # a week of sample sales so charts and demand estimates have data
        for days_ago in range(6, 0, -1):
            d = (date.today() - timedelta(days=days_ago)).isoformat()
            total, lines = 0, []
            for pid, price in ((1, 500), (2, 150), (3, 400), (4, 250), (5, 110)):
                qty = rng.randint(0, 3)
                if qty:
                    lines.append((pid, qty, price))
                    total += qty * price
            if lines:
                cur = conn.execute(
                    "INSERT INTO sales(sale_date,total_amount,payment_type) VALUES(?,?,?)", (d, total, "cash")
                )
                conn.executemany(
                    "INSERT INTO sale_items(sale_id,product_id,quantity,unit_price) VALUES(?,?,?,?)",
                    [(cur.lastrowid, p, q, pr) for p, q, pr in lines],
                )
        conn.commit()
    return True


def get_products():
    return query("SELECT * FROM products ORDER BY name")


def get_customers():
    return query("SELECT * FROM customers ORDER BY name")


def find_customer(name):
    if not name:
        return None
    rows = query("SELECT * FROM customers WHERE lower(name)=lower(?)", (name.strip(),))
    return rows[0] if rows else None


def customer_balance(customer_id):
    row = query(
        "SELECT COALESCE(SUM(CASE WHEN type='udhaar' THEN amount ELSE -amount END),0) AS b "
        "FROM credit_transactions WHERE customer_id=?",
        (customer_id,),
    )[0]
    return row["b"]


def balances_df():
    return query_df(
        "SELECT c.name AS Customer, c.phone AS Phone, "
        "COALESCE(SUM(CASE WHEN t.type='udhaar' THEN t.amount ELSE -t.amount END),0) AS Balance "
        "FROM customers c LEFT JOIN credit_transactions t ON t.customer_id=c.customer_id "
        "GROUP BY c.customer_id ORDER BY Balance DESC"
    )


def avg_daily_sales(product_id, days=14):
    since = (date.today() - timedelta(days=days)).isoformat()
    row = query(
        "SELECT COALESCE(SUM(si.quantity),0) AS q FROM sale_items si JOIN sales s ON s.sale_id=si.sale_id "
        "WHERE si.product_id=? AND s.sale_date>=?",
        (product_id, since),
    )[0]
    return row["q"] / days


def stock_status():
    """Per-product stock, minimum level, daily demand and estimated days left."""
    out = []
    for p in get_products():
        demand = avg_daily_sales(p["product_id"])
        days_left = p["stock_qty"] / demand if demand > 0 else None
        urgent = p["stock_qty"] < p["min_stock"] or (days_left is not None and days_left <= 3)
        out.append({"row": p, "demand": demand, "days_left": days_left, "urgent": urgent})
    return out


def find_products_in_text(text):
    """Find products mentioned in text (by name or alias) with quantities."""
    text = text.lower()
    found = []
    for p in get_products():
        names = [p["name"].lower()] + [a.strip().lower() for a in (p["aliases"] or "").split(",") if a.strip()]
        for alias in sorted(set(names), key=len, reverse=True):
            if re.search(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", text):
                m = re.search(
                    rf"(\d+(?:\.\d+)?)\s*(?:x|pcs|piece|pieces|kg|packet|packets|pack|packs|bori|dabba|dabbe)?\s*{re.escape(alias)}",
                    text,
                )
                found.append({"product_id": p["product_id"], "name": p["name"], "qty": float(m.group(1)) if m else 1.0})
                break
    return found


# --------------------------------------------------------------------------
# Language understanding (Groq LLM first, rule-based fallback)
# --------------------------------------------------------------------------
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
        'intent (one of "sale","expense","payment","balance","low_stock","restock_advice","summary","other"), '
        'customer (string or null), items (list of {"product": string, "qty": number}), '
        'amount (number or null), payment ("cash","udhaar" or null), budget (number or null), category (string or null). '
        "A customer taking goods on credit is a sale with payment=udhaar. A customer paying back money is intent payment. "
        "Known products: " + ", ".join(p["name"] for p in get_products())
    )
    try:
        resp = client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": text}],
            response_format={"type": "json_object"},
            temperature=0,
        )
        data = json.loads(resp.choices[0].message.content)
    except Exception:
        return None
    items = []
    for it in data.get("items") or []:
        for hit in find_products_in_text(str(it.get("product", ""))):
            items.append({**hit, "qty": float(it.get("qty") or 1)})
    return {
        "intent": data.get("intent", "other"),
        "customer": data.get("customer"),
        "items": items,
        "amount": data.get("amount"),
        "payment": data.get("payment"),
        "budget": data.get("budget"),
        "category": data.get("category"),
        "source": "groq",
    }


def rule_parse(text):
    low = text.lower()
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*\.?\d*", low)]
    items = find_products_in_text(text)
    intent = {"intent": "other", "customer": None, "items": items, "amount": None,
              "payment": None, "budget": None, "category": None, "source": "rules"}
    ko = re.search(r"\b([a-z]{2,20})\s+ko\b", low)
    ne = re.search(r"\b([a-z]{2,20})\s+ne\b", low)
    known = [c["name"] for c in get_customers() if re.search(rf"\b{re.escape(c['name'].lower())}\b", low)]
    name = known[0] if known else None

    if re.search(r"khareed|kharid|budget|restock|kya lun|kya len|kya khareed", low) and nums:
        intent.update(intent="restock_advice", budget=nums[0])
    elif re.search(r"hisaab|hisab|summary|report", low):
        intent.update(intent="summary")
    elif re.search(r"khatam|kam ho|low stock|stock|short", low) and not re.search(r"udhaar|udhar", low):
        intent.update(intent="low_stock")
    elif re.search(r"udhaar|udhar|credit", low) and (items or nums) and not re.search(r"kitna|balance|baqi|baaki", low):
        intent.update(intent="sale", payment="udhaar", customer=name or (ko.group(1).title() if ko else None),
                      amount=None if items else nums[0])
    elif re.search(r"kitna|balance|baqi|baaki|kitne", low) and name:
        intent.update(intent="balance", customer=name)
    elif re.search(r"diye|diya|ada|wapis|jama|payment|paid|de diye", low) and nums and (name or ne):
        intent.update(intent="payment", customer=name or ne.group(1).title(), amount=nums[0])
    elif re.search(r"kharcha|expense|bill|kiraya|rent|bijli|salary|tankhwah", low) and nums:
        cat = next((w for w in ("rent", "kiraya", "bijli", "salary", "tankhwah", "bill") if w in low), "General")
        intent.update(intent="expense", amount=nums[0], category=cat.title())
    elif re.search(r"sale|bech|bik|sold", low) and (items or nums):
        intent.update(intent="sale", payment="cash", amount=None if items else nums[0])
    return intent


def parse_intent(text):
    return llm_parse(text) or rule_parse(text)


# --------------------------------------------------------------------------
# Actions (the only code that writes to the database)
# --------------------------------------------------------------------------
def execute_action(action):
    with closing(connect()) as conn:
        if action["type"] == "sale":
            cust_id = None
            if action.get("customer"):
                row = conn.execute("SELECT customer_id FROM customers WHERE lower(name)=lower(?)",
                                   (action["customer"],)).fetchone()
                cust_id = row["customer_id"] if row else conn.execute(
                    "INSERT INTO customers(name) VALUES(?)", (action["customer"],)).lastrowid
            cur = conn.execute(
                "INSERT INTO sales(sale_date,total_amount,payment_type,customer_id) VALUES(?,?,?,?)",
                (today(), action["total"], action["payment"], cust_id),
            )
            for it in action["items"]:
                conn.execute("INSERT INTO sale_items(sale_id,product_id,quantity,unit_price) VALUES(?,?,?,?)",
                             (cur.lastrowid, it["product_id"], it["qty"], it["price"]))
                conn.execute("UPDATE products SET stock_qty=MAX(stock_qty-?,0) WHERE product_id=?",
                             (it["qty"], it["product_id"]))
            if action["payment"] == "udhaar":
                conn.execute("INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note) VALUES(?,?,?,?,?)",
                             (cust_id, "udhaar", action["total"], today(), f"Sale #{cur.lastrowid}"))
        elif action["type"] == "expense":
            conn.execute("INSERT INTO expenses(expense_date,category,amount,note) VALUES(?,?,?,?)",
                         (today(), action["category"], action["amount"], action.get("note", "")))
        elif action["type"] == "payment":
            conn.execute("INSERT INTO credit_transactions(customer_id,type,amount,txn_date,note) VALUES(?,?,?,?,?)",
                         (action["customer_id"], "payment", action["amount"], today(), "Payment received"))
        conn.commit()
    return "Record save ho gaya."


# --------------------------------------------------------------------------
# The three agents. Each returns {"reply": str, "action": dict | None}.
# All numbers come from the database, never from the language model.
# --------------------------------------------------------------------------
def business_manager(intent):
    kind = intent["intent"]
    if kind == "sale":
        lines, total = [], 0.0
        products = {p["product_id"]: p for p in get_products()}
        for it in intent["items"]:
            p = products[it["product_id"]]
            if it["qty"] > p["stock_qty"]:
                return {"reply": f"{p['name']} ka stock sirf {p['stock_qty']:g} bacha hai, {it['qty']:g} nahi becha ja sakta.", "action": None}
            lines.append({"product_id": p["product_id"], "name": p["name"], "qty": it["qty"], "price": p["sale_price"]})
            total += it["qty"] * p["sale_price"]
        if not lines:
            if not intent.get("amount"):
                return {"reply": "Kitne ki sale hui? Raqam ya cheez likhein.", "action": None}
            total = float(intent["amount"])
        pay = intent.get("payment") or "cash"
        cust = (intent.get("customer") or "").strip().title() or None
        if pay == "udhaar" and not cust:
            return {"reply": "Kis customer ko udhaar diya? Naam likhein, jaise: Ali ko 3 oil udhaar diya.", "action": None}
        action = {"type": "sale", "items": lines, "total": total, "payment": pay, "customer": cust}
        what = ", ".join(f"{l['qty']:g} x {l['name']}" for l in lines) or "total sale"
        new = " (naya customer)" if cust and not find_customer(cust) else ""
        who = f" - {cust}{new} ke khate mein udhaar" if pay == "udhaar" else " - cash"
        return {"reply": f"Sale: {what} = {money(total)}{who}.", "action": action}
    if kind == "expense":
        amt = float(intent.get("amount") or 0)
        if amt <= 0:
            return {"reply": "Kharcha kitna hua? Raqam likhein.", "action": None}
        cat = intent.get("category") or "General"
        return {"reply": f"Kharcha: {money(amt)} ({cat}).",
                "action": {"type": "expense", "amount": amt, "category": cat}}
    if kind == "payment":
        cust = find_customer(intent.get("customer"))
        if not cust:
            return {"reply": f"'{intent.get('customer')}' naam ka customer nahi mila.", "action": None}
        bal = customer_balance(cust["customer_id"])
        amt = float(intent.get("amount") or 0)
        if bal <= 0:
            return {"reply": f"{cust['name']} ka koi udhaar baqi nahi.", "action": None}
        amt = min(amt, bal)
        return {"reply": f"{cust['name']} se {money(amt)} wasool. Baqi udhaar {money(bal - amt)} rahega.",
                "action": {"type": "payment", "customer_id": cust["customer_id"], "amount": amt}}
    if kind == "balance":
        cust = find_customer(intent.get("customer"))
        if not cust:
            return {"reply": "Customer ka naam nahi mila.", "action": None}
        return {"reply": f"{cust['name']} ka udhaar {money(customer_balance(cust['customer_id']))} hai.", "action": None}
    return {"reply": "Samajh nahi aaya.", "action": None}


def inventory_agent(intent):
    urgent = [s for s in stock_status() if s["urgent"]]
    if not urgent:
        return {"reply": "Sab cheezon ka stock theek hai.", "action": None}
    lines = []
    for s in urgent:
        p = s["row"]
        extra = f", andaza {s['days_left']:.0f} din ka stock" if s["days_left"] is not None else ""
        lines.append(f"- {p['name']}: {p['stock_qty']:g} bacha (kam az kam {p['min_stock']:g}){extra}")
    return {"reply": "Yeh cheezen kam hain:\n" + "\n".join(lines), "action": None}


def advisor_agent(intent):
    budget = float(intent.get("budget") or 0)
    urgent = sorted(
        (s for s in stock_status() if s["urgent"]),
        key=lambda s: s["row"]["stock_qty"] / max(s["row"]["min_stock"], 1),
    )
    remaining, lines = budget, []
    for s in urgent:
        p = s["row"]
        want = max(p["min_stock"] * 2 - p["stock_qty"], 1)
        qty = min(want, remaining // p["cost_price"] if p["cost_price"] else 0)
        if qty >= 1:
            cost = qty * p["cost_price"]
            remaining -= cost
            lines.append(f"- {qty:g} x {p['name']} = {money(cost)}")
    if not lines:
        return {"reply": "Is budget mein koi zaroori cheez nahi aati, ya sab stock theek hai.", "action": None}
    reply = "Pehle yeh khareedein:\n" + "\n".join(lines) + f"\nBachat: {money(remaining)}"
    client = llm_client()
    if client:
        try:
            resp = client.chat.completions.create(
                model=GROQ_MODEL,
                messages=[{"role": "user", "content":
                           "In one short Roman Urdu sentence, give a friendly tip for a shopkeeper about this "
                           "restocking list (do not change any numbers):\n" + reply}],
                temperature=0.3,
            )
            reply += "\n\nTip: " + resp.choices[0].message.content.strip()
        except Exception:
            pass
    return {"reply": reply, "action": None}


def daily_summary(intent):
    sales = query("SELECT COALESCE(SUM(total_amount),0) AS t FROM sales WHERE sale_date=?", (today(),))[0]["t"]
    exp = query("SELECT COALESCE(SUM(amount),0) AS t FROM expenses WHERE expense_date=?", (today(),))[0]["t"]
    df = balances_df()
    top = df.iloc[0] if len(df) and df.iloc[0]["Balance"] > 0 else None
    low = inventory_agent(intent)["reply"]
    reply = (f"Aaj ki sale {money(sales)}, kharcha {money(exp)}.\n"
             f"Sab se bada udhaar: {top['Customer']} ({money(top['Balance'])})\n" if top is not None
             else f"Aaj ki sale {money(sales)}, kharcha {money(exp)}.\nKoi udhaar baqi nahi.\n")
    return {"reply": reply + low, "action": None}


# --------------------------------------------------------------------------
# Coordinator (LangGraph if installed, plain router otherwise)
# --------------------------------------------------------------------------
class State(TypedDict, total=False):
    text: str
    intent: dict
    agents: list
    reply: str
    action: dict


def node_parse(state):
    return {"intent": parse_intent(state["text"])}


def make_node(name, fn):
    def node(state):
        out = fn(state["intent"])
        return {"agents": name, "reply": out["reply"], "action": out["action"]}
    return node


def node_summary(state):
    out = daily_summary(state["intent"])
    return {"agents": ["Business Manager", "Inventory Intelligence"], "reply": out["reply"], "action": None}


def node_other(state):
    return {"agents": [], "action": None, "reply": (
        "Samajh nahi aaya. Aise likhein:\n- Aaj 2000 ki sale hui\n- Ali ko 3 oil udhaar diya\n"
        "- Sara ne 500 diye\n- Kya khatam ho raha hai?\n- 5000 hain, kya khareedun?\n- Subah ka hisaab")}


NODES = {
    "manager": make_node(["Business Manager"], business_manager),
    "inventory": make_node(["Inventory Intelligence"], inventory_agent),
    "advisor": make_node(["Inventory Intelligence", "AI Business Advisor"], advisor_agent),
    "summary": node_summary,
    "other": node_other,
}
ROUTES = {"sale": "manager", "expense": "manager", "payment": "manager", "balance": "manager",
          "low_stock": "inventory", "restock_advice": "advisor", "summary": "summary"}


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


def run_agents(text):
    graph = build_graph()
    if graph:
        return graph.invoke({"text": text})
    state = {"text": text}
    state.update(node_parse(state))
    state.update(NODES[route(state)](state))
    return state


# --------------------------------------------------------------------------
# Streamlit user interface
# --------------------------------------------------------------------------
def handle_message(text):
    result = run_agents(text)
    reply = result["reply"]
    if result.get("action"):
        st.session_state.pending = result["action"]
        reply += "\n\nKya yeh record save kar doon?"
    else:
        st.session_state.pending = None
    st.session_state.messages.append({"role": "assistant", "content": reply, "agents": result.get("agents", [])})


def chat_tab():
    for m in st.session_state.messages:
        with st.chat_message(m["role"]):
            st.write(m["content"])
            if m.get("agents"):
                st.caption("Agents: " + " + ".join(m["agents"]))
    if st.session_state.pending:
        c1, c2, _ = st.columns([1, 1, 4])
        if c1.button("Confirm", type="primary"):
            msg = execute_action(st.session_state.pending)
            st.session_state.pending = None
            st.session_state.messages.append({"role": "assistant", "content": msg, "agents": ["Business Manager"]})
            st.rerun()
        if c2.button("Cancel"):
            st.session_state.pending = None
            st.session_state.messages.append({"role": "assistant", "content": "Theek hai, record save nahi kiya."})
            st.rerun()


def dashboard_tab():
    sales = query("SELECT COALESCE(SUM(total_amount),0) AS t FROM sales WHERE sale_date=?", (today(),))[0]["t"]
    exp = query("SELECT COALESCE(SUM(amount),0) AS t FROM expenses WHERE expense_date=?", (today(),))[0]["t"]
    udhaar = balances_df()["Balance"].clip(lower=0).sum()
    low = sum(1 for s in stock_status() if s["urgent"])
    a, b, c, d = st.columns(4)
    a.metric("Aaj ki sale", money(sales))
    b.metric("Aaj ka kharcha", money(exp))
    c.metric("Total udhaar", money(udhaar))
    d.metric("Kam stock items", low)
    since = (date.today() - timedelta(days=6)).isoformat()
    df = query_df("SELECT sale_date AS Date, SUM(total_amount) AS Sales FROM sales WHERE sale_date>=? GROUP BY sale_date", (since,))
    if df.empty:
        st.info("Abhi sales ka data nahi hai.")
    else:
        st.plotly_chart(px.bar(df, x="Date", y="Sales", title="Pichle 7 din ki sale"), width="stretch")
    stock = pd.DataFrame([{"Product": s["row"]["name"], "Stock": s["row"]["stock_qty"], "Minimum": s["row"]["min_stock"]}
                          for s in stock_status()])
    if not stock.empty:
        st.plotly_chart(px.bar(stock, x="Product", y=["Stock", "Minimum"], barmode="group", title="Stock vs minimum level"),
                        width="stretch")


def inventory_tab():
    df = query_df("SELECT name AS Product, aliases AS Aliases, unit AS Unit, stock_qty AS Stock, min_stock AS Minimum, "
                  "cost_price AS Cost, sale_price AS Price FROM products ORDER BY name")
    st.dataframe(df, width="stretch", hide_index=True)
    with st.form("product_form", clear_on_submit=True):
        st.subheader("Add or update a product")
        c1, c2 = st.columns(2)
        name = c1.text_input("Product name")
        aliases = c2.text_input("Other names (comma separated)", placeholder="tel, oil")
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
                    (name.strip(), aliases.strip(), stock, minimum, cost, price),
                )
                conn.commit()
            st.rerun()


def udhaar_tab():
    df = balances_df()
    if df.empty:
        st.info("Abhi koi customer nahi hai.")
        return
    st.dataframe(df, width="stretch", hide_index=True)
    owing = df[df["Balance"] > 0]
    if not owing.empty:
        who = st.selectbox("WhatsApp yaad-dehani ke liye customer", owing["Customer"])
        amt = owing[owing["Customer"] == who]["Balance"].iloc[0]
        st.code(f"Assalam o Alaikum {who}, aap ka {money(amt)} udhaar baqi hai. "
                "Jab suhoolat ho ada kar dein. Shukriya!", language=None)


def main():
    st.set_page_config(page_title="DukaanSaathi AI", page_icon="🛍", layout="wide")
    init_db()
    st.session_state.setdefault("messages", [{"role": "assistant", "agents": [], "content":
        "Assalam o Alaikum! Main DukaanSaathi hoon. Apni sale, udhaar, kharcha ya stock ke baare mein likhein."}])
    st.session_state.setdefault("pending", None)

    with st.sidebar:
        st.title("DukaanSaathi AI")
        st.caption("Har dukaan ka digital dimagh")
        st.write("Language model: " + ("Groq connected" if llm_client() else "Rule-based mode (no GROQ_API_KEY)"))
        st.write("Agent routing: " + ("LangGraph" if StateGraph else "Built-in router"))
        if query("SELECT 1 FROM products LIMIT 1"):
            st.caption("Sample data is only available on an empty database.")
        elif st.button("Load sample shop data"):
            seed_demo_data()
            st.rerun()

    prompt = st.chat_input("Masalan: Ali ko 3 oil udhaar diya")
    if prompt:
        st.session_state.messages.append({"role": "user", "content": prompt})
        handle_message(prompt)

    st.title("🛍 DukaanSaathi AI")
    tab_chat, tab_dash, tab_inv, tab_udhaar = st.tabs(["Chat", "Dashboard", "Inventory", "Udhaar khata"])
    with tab_chat:
        chat_tab()
    with tab_dash:
        dashboard_tab()
    with tab_inv:
        inventory_tab()
    with tab_udhaar:
        udhaar_tab()


if __name__ == "__main__":
    main()
