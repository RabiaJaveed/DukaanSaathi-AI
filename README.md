# DukaanSaathi AI

**Har dukaan ka digital dimagh.** An agentic AI assistant that helps small Pakistani shopkeepers manage sales, expenses, inventory and udhaar (customer credit) by simply chatting in English, Urdu or Roman Urdu.

> Example: type `Ali ko 3 oil udhaar diya` and the app records the credit sale, reduces the oil stock and warns you if oil is running low.

## The problem

Many small retailers still run their shops with handwritten registers and mental calculation. This leads to manual record keeping, stock mistakes, forgotten udhaar and weak buying decisions. Most accounting apps are form-heavy, English-first and designed for bigger businesses.

## Features

- **Chat is the ledger:** record sales, expenses, udhaar and repayments from chat messages, or use the quick-action buttons (Subah ka Hisaab, Low Stock, Udhaar List, Budget Advice, Aaj ki Sales).
- **Preview, confirm, undo:** every change is previewed and saved only after you press Confirm. **Undo latest change** reverses the last record and keeps it in the history as reverted.
- **Tap-to-clarify:** if a message matches more than one customer (Ali Raza or Ali Khan) or product (Cooking Oil or Mustard Oil), the app asks you to tap the right one instead of guessing. Spelling variants are matched with RapidFuzz.
- **Three cooperating agents** coordinated by a LangGraph router:
  - *Business Manager* records sales, expenses, udhaar and payments.
  - *Inventory Intelligence* tracks stock against minimum levels and estimates days of stock left from recent sales.
  - *AI Business Advisor* turns a budget into a restocking list ranked by urgency and margin.
- **Agent trail and audit log:** each reply shows which agents worked on it, and every database change is logged with the original message.
- **Live dashboard:** sales, expenses, pending udhaar, low-stock alerts, 7-day sales chart and stock chart.
- **Shop reports:** generate daily, weekly, monthly or annual reports with sales, estimated profit,
  expenses, product performance, udhaar and repayment details; download the report as PDF and its tables as CSV.
- **Analytical dashboard:** compare 7, 30 or 90 days of sales, expenses, gross profit, net profit,
  udhaar status, records and stock alerts.
- **Shopkeeper login:** each shopkeeper account creates a separate shop database.
- **Feature selection at signup:** choose Khata, Stock, Invoice, Staff, Supplier and Sales Report modules; selections are saved to the shop account and control available sections.
- **Shop-data RAG assistant:** ask which products sell most or what to replenish; it retrieves
  your saved sales and stock data for its suggestions, with a local analysis fallback.
- **Udhaar tracker:** add udhaar with the date taken and a return-by date, see each entry as Pending, Partial, Overdue or Paid, record a payment against a specific entry or mark it fully paid, change a return date, and remove paid entries from the list (history is kept). Wrongly entered unpaid entries can be deleted. Every change is previewed and can be undone.
- **Invoice generation:** create and save customer invoices, deduct sold stock, record sales and outstanding udhaar,
  browse invoice history and download a professional PDF. Discounts and payments are validated against the invoice total.
- **Staff management:** store staff names, phone numbers, roles and monthly salaries; record attendance, salary payments
  and advances with history.
- **Supplier ledger:** add suppliers and track purchases and supplier payments with an outstanding balance.
- **Records:** add customers (including duplicate names, distinguished by phone and customer ID), udhaar tracker, inventory, transaction history, manual expense and add-stock forms, and CSV export for udhaar, inventory and transactions.
- **WhatsApp reminders:** save a customer's number and open a ready-to-send udhaar reminder.
- **About pages:** problem, agents, workflow, database and technology inside the app.
- **Works without an API key:** a rule-based Roman Urdu parser is built in. Add a Groq key for more flexible language understanding (validated with a strict Pydantic schema).
- **Zero-LLM-math guardrail:** all totals, balances, stock and budget plans are calculated by Python and SQL, never by the language model.

## System workflow

```mermaid
flowchart TD
    A[Shopkeeper] --> B[Streamlit interface]
    B --> C[Python backend: validate and route]
    C --> D{LangGraph coordinator}
    D --> E[Business Manager]
    D --> F[Inventory Intelligence]
    D --> G[AI Business Advisor]
    E --> H[(Supabase shop schema or local SQLite)]
    F --> H
    G --> H
    C -. language understanding .-> I[Groq language model]
    E --> J[Reply, confirm and live dashboard]
    F --> J
    G --> J
```

## Example messages

| You write | What happens |
| --- | --- |
| `Aaj 2000 ki sale hui` | Previews a Rs. 2,000 cash sale |
| `Ali ko 3 oil udhaar diya` | Asks which Ali and which oil, then previews the credit sale |
| `Ali Raza ko 2 kg sugar udhaar diya` | Previews the credit sale and the stock deduction |
| `Sara ne 500 diye` | Previews a Rs. 500 repayment from Sara |
| `1500 ka expense transport` | Previews a transport expense |
| `oil stock kitna hai?` | Shows stock for the oil you choose |
| `Low stock check` | Lists items at or below minimum, with days of stock left |
| `5000 budget advice` | Builds a restocking list that fits Rs. 5,000 |
| `Ali Khan ka kitna udhaar hai` | Shows Ali Khan's balance |
| `Subah ka hisaab` | Daily summary: sales, expenses, low stock, top udhaar |

## Quick start

```bash
git clone https://github.com/<your-username>/DukaanSaathi-AI.git
cd DukaanSaathi-AI
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
streamlit run app.py
```

On first launch, use the **Login** or **Sign up** page to access a shop account.
Sign up once per username. Account details (passwords are stored as salted hashes) and
shop records use a separate storage space for each shop. Without `DATABASE_URL`, the app
uses per-shop SQLite files. With `DATABASE_URL`, authentication uses PostgreSQL and each
shop's business tables live in its own PostgreSQL schema. Use **Logout** in the sidebar to
end the current session.

New or empty shops are automatically populated once from [`sample_shop.json`](./sample_shop.json),
so you can explore the dashboard without manually loading data. The file includes six products,
four customers, 30 days of sales, udhaar entries and seven expense entries. Existing shop
records are not overwritten. These are demo records; replace or reset them before tracking
real business activity.

### Optional: enable the Groq language model

Get a free key from [console.groq.com](https://console.groq.com), then set it as an environment variable:

```bash
export GROQ_API_KEY="your-key-here"       # Windows PowerShell: $env:GROQ_API_KEY="your-key-here"
```

The model defaults to `llama-3.3-70b-versatile`. If Groq retires it, set another available model with `GROQ_MODEL`.

## Deploy on Streamlit Community Cloud

1. Push this repository to GitHub (the `.gitignore` already keeps secrets and the local database out).
2. On [share.streamlit.io](https://share.streamlit.io) choose **Create app**, select your repository, branch `main` and main file `app.py`.
3. Open **Advanced settings → Secrets** and add any required secrets:

   ```toml
   GROQ_API_KEY = "your-key-here"
   ```

4. To persist accounts and shop records, add a `DATABASE_URL` secret as described below.
   The app creates its authentication and per-shop business tables automatically. Without
   this secret, accounts and shop records use local SQLite and may disappear when Cloud restarts.

5. Click **Deploy** and copy the public URL for your submission.

### Configure Supabase for accounts and shop records

1. Open your Supabase project and select **Connect**.
2. Choose **URI** and the **Session pooler** connection method. Copy the complete URI
   Supabase provides; use that URI rather than manually assembling the hostname or port.
3. If the URI contains a password placeholder, replace only that placeholder with the
   project's database password. This is the database password, not your Supabase account
   password. If you have forgotten it, reset it under **Project Settings → Database**.
4. Require SSL by adding `?sslmode=require` to the end of the URI. If the URI already has
   query parameters, add `&sslmode=require` instead. If the password contains reserved URL
   characters (such as `@`, `:`, `/` or `#`), URL-encode those characters in the password.
5. In Streamlit Cloud, open the app's **Settings → Secrets** and add the complete URI as
   the value of `DATABASE_URL`, for example as a TOML key-value entry:
   `DATABASE_URL = "paste-the-complete-URI-here"`. Replace the example text with the real
   URI; the placeholder is not a working value. Save the secret to restart the app.

Keep the connection URI private. Do not commit it to Git or share it publicly. If it is
exposed, reset the Supabase database password and update the Streamlit secret.

With `DATABASE_URL` configured, the app stores authentication tables in the default PostgreSQL
schema and creates an isolated `shop_<id>` schema for each shop's products, customers, sales,
expenses, udhaar and audit records. A new or empty shop is populated once from
[`sample_shop.json`](./sample_shop.json); existing records are not overwritten. If a previous
per-shop SQLite file and its old local account database are available, the app matches the
signed-in username and copies that shop's records into PostgreSQL once before considering
sample data. Without `DATABASE_URL`, each shop continues to use its own local SQLite file,
which may be lost when Streamlit Community Cloud restarts.

## Database design

| Table | Main fields |
| --- | --- |
| `products` | product_id, name, aliases, category, unit, stock_qty, min_stock, cost_price, sale_price |
| `customers` | customer_id, name, phone, credit_limit |
| `sales` | sale_id, sale_date, total_amount, payment_type, customer_id, status |
| `sale_items` | sale_item_id, sale_id, product_id, quantity, unit_price |
| `expenses` | expense_id, expense_date, category, amount, note, status |
| `credit_transactions` | transaction_id, customer_id, type (udhaar or payment), amount, txn_date, due_date, note, status, applies_to, archived |
| `audit_logs` | log_id, timestamp, raw_input, agent_used, action_taken, reference_id, action_type, payload, undone |

A customer's udhaar balance is the sum of their confirmed `udhaar` entries minus their confirmed `payment` entries. Undo marks records as `reverted` instead of deleting them. Each udhaar entry's status (Paid, Partial, Pending, Overdue) is worked out from its payments: a payment made for a specific entry goes to that entry, and any other payment clears the oldest entries first.

## Project structure

```
DukaanSaathi-AI/
├── app.py              # Streamlit app, agents, coordinator and database logic
├── requirements.txt
├── README.md
└── .gitignore
```

`app.py` is kept in one file for simplicity. As the project grows, split it into `utils/database.py`, `utils/agents.py` and `utils/forecasting.py`.

## Tech stack

Python, Streamlit, Supabase PostgreSQL, SQLite, LangGraph, Groq API, Pydantic, RapidFuzz,
Pandas and Plotly.

## Limitations

- Single shop and single user in this version.
- Roman Urdu has no standard spelling, so unusual phrasings may not be understood; the app then shows example messages.
- Stock-left estimates use the last 14 days of sales and need real sales history to be reliable.
- Prices in the sample data are only examples.

## Roadmap

- Urdu voice-based sales entry
- OCR for receipts and handwritten registers
- WhatsApp notifications and automatic udhaar reminders
- Demand forecasting with scikit-learn
- Supplier price comparison
- Shared access for multiple staff members per shop
- Android app

## Team

Add your team members and roles here.

## License

Choose a license (for example MIT) before making the repository public.
