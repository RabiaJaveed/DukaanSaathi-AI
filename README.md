# DukaanSaathi AI

**Har dukaan ka digital dimagh.** An agentic AI assistant that helps small Pakistani shopkeepers manage sales, expenses, inventory and udhaar (customer credit) by simply chatting in English, Urdu or Roman Urdu.

> Example: type `Ali ko 3 oil udhaar diya` and the app records the credit sale, reduces the oil stock and warns you if oil is running low.

## The problem

Many small retailers still run their shops with handwritten registers and mental calculation. This leads to manual record keeping, stock mistakes, forgotten udhaar and weak buying decisions. Most accounting apps are form-heavy, English-first and designed for bigger businesses.

## Features

- **Chat is the ledger:** record sales, expenses, udhaar and repayments from chat messages.
- **Confirm before saving:** every change is previewed and only saved after you press Confirm.
- **Three cooperating agents** coordinated by a LangGraph router:
  - *Business Manager* records sales, expenses, udhaar and payments.
  - *Inventory Intelligence* tracks stock against minimum levels and estimates days of stock left from recent sales.
  - *AI Business Advisor* turns a budget into a prioritised restocking list.
- **Agent trail:** each reply shows which agents did the work.
- **Live dashboard:** today's sales and expenses, total udhaar, low-stock count, 7-day sales and stock charts.
- **Udhaar khata** with a ready-to-copy WhatsApp reminder message.
- **Works without an API key:** a built-in rule-based parser handles common Roman Urdu messages. Add a Groq key for more flexible language understanding.
- All numbers (totals, balances, stock) are calculated by Python and SQL, never by the language model.

## System workflow

```mermaid
flowchart TD
    A[Shopkeeper] --> B[Streamlit interface]
    B --> C[Python backend: validate and route]
    C --> D{LangGraph coordinator}
    D --> E[Business Manager]
    D --> F[Inventory Intelligence]
    D --> G[AI Business Advisor]
    E --> H[(SQLite database)]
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
| `Aaj 2000 ki sale hui` | Records a Rs. 2,000 cash sale |
| `Ali ko 3 oil udhaar diya` | Adds Rs. 1,500 to Ali's udhaar and reduces oil stock by 3 |
| `Sara ne 500 diye` | Records a repayment of Rs. 500 from Sara |
| `Bijli ka bill 3500` | Records an electricity expense |
| `Kya khatam ho raha hai?` | Lists items below minimum stock with days left |
| `5000 hain, kya khareedun?` | Builds a restocking list that fits Rs. 5,000 |
| `Ali ka kitna udhaar hai` | Shows Ali's balance |
| `Subah ka hisaab` | Daily summary: sales, expenses, biggest udhaar, low stock |

## Quick start

```bash
git clone https://github.com/<your-username>/DukaanSaathi-AI.git
cd DukaanSaathi-AI
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
streamlit run app.py
```

On first launch the database is empty. Click **Load sample shop data** in the sidebar to try the app with demo products and customers.

### Optional: enable the Groq language model

Get a free key from [console.groq.com](https://console.groq.com), then set it as an environment variable:

```bash
export GROQ_API_KEY="your-key-here"       # Windows PowerShell: $env:GROQ_API_KEY="your-key-here"
```

The model defaults to `llama-3.3-70b-versatile`. If Groq retires it, set another available model with `GROQ_MODEL`.

## Deploy on Streamlit Community Cloud

1. Push this repository to GitHub (the `.gitignore` already keeps secrets and the local database out).
2. On [share.streamlit.io](https://share.streamlit.io) choose **Create app**, select your repository, branch `main` and main file `app.py`.
3. Open **Advanced settings, Secrets** and add:

   ```toml
   GROQ_API_KEY = "your-key-here"
   ```

4. Click **Deploy** and copy the public URL for your submission.

> **Important:** Streamlit Community Cloud storage is temporary. The SQLite file can be reset when the app restarts or redeploys. This is fine for demos (use **Load sample shop data**), but a production version should move to a hosted database such as PostgreSQL.

## Database design

| Table | Main fields |
| --- | --- |
| `products` | product_id, name, aliases, category, unit, stock_qty, min_stock, cost_price, sale_price |
| `customers` | customer_id, name, phone, credit_limit |
| `sales` | sale_id, sale_date, total_amount, payment_type, customer_id |
| `sale_items` | sale_item_id, sale_id, product_id, quantity, unit_price |
| `expenses` | expense_id, expense_date, category, amount, note |
| `credit_transactions` | transaction_id, customer_id, type (udhaar or payment), amount, txn_date, note |

A customer's udhaar balance is the sum of their `udhaar` entries minus their `payment` entries.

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

Python, Streamlit, SQLite, LangGraph, Groq API, Pandas, Plotly.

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
- Multi-shop support with PostgreSQL
- Android app

## Team

Add your team members and roles here.

## License

Choose a license (for example MIT) before making the repository public.
