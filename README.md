# BillDesk — Restaurant & Cafe Billing System

A simple billing system for restaurants and cafes: manage your menu, create
bills in seconds, with GST split into CGST + SGST, optional discount, printable
receipts and a full bill history.

This project has **two versions** of the same app:

## 1. Flask version (server, SQLite) — the real product

Runs on your own computer or server. All data lives in **one SQLite file**
(`billing.db` by default) on the machine running the app. It is **not**
cloud-synced and **not** backed up automatically — use the in-app
**Backup DB** button regularly and keep the downloaded file somewhere safe.

By default the app listens on `127.0.0.1` only, meaning **only that one
computer** can open it. Other devices cannot reach it unless you explicitly
bind to the network (see "Sharing on your shop network" below).

**Run it:**

```bash
pip install -r requirements.txt
python app.py
```

Then open http://127.0.0.1:5000

This runs the production server (waitress, debug off) — not Flask's
development debugger.

**First run — demo login or set your admin password:** the first time you
open the app it shows a setup screen where **you** choose your personal
admin password (minimum 8 characters). There is no default owner password
and none is hardcoded anywhere; your password is stored only as a salted
hash in the database. Write it down somewhere safe: if you forget it, it
can only be reset by someone with direct access to the database file.

There is also a built-in **demo account** so anyone can try the software
immediately: username `admin`, password `demo-8875` — the login page
itself shows these credentials. The demo password is public by design, so
never rely on it to protect real shop data; create your personal account
for real use. Owner login: leave the username blank (or type `owner`) and
enter the password you set at setup. Every page requires login either way.

**Configuration (environment variables):**

| Variable | Default | Purpose |
|---|---|---|
| `BILLDESK_DB` | `billing.db` next to `app.py` | Database file path |
| `BILLDESK_SECRET_KEY` | random per start | Session secret — set a long random value so logins survive restarts; never commit a real value |
| `BILLDESK_HOST` | `127.0.0.1` | Bind address (see sharing warning below) |
| `BILLDESK_PORT` | `5000` | Port |

Example:

```bash
BILLDESK_SECRET_KEY="paste-a-long-random-string" \
BILLDESK_DB="/path/to/billing.db" \
python app.py
```

**Sharing on your shop network:** set `BILLDESK_HOST=0.0.0.0` and other
devices on the same Wi-Fi/LAN can open `http://<this-computer's-IP>:5000`
and share the same bills (login still required). ⚠️ This is plain **HTTP**,
not HTTPS — anyone on that network could in principle intercept the login.
Only do this on a trusted private network, never expose it directly to the
internet, and put it behind HTTPS (e.g. a reverse proxy) if it ever leaves
the shop LAN.

**Features**

- Admin login (owner-set password on first run, plus a built-in demo
  account shown on the login page) + CSRF protection on every form
- Menu item management — add, edit, delete items with name, category,
  price and optional stock; invalid input shows a clear error, nothing
  fails silently
- New bill screen — pick items with +/− quantity steppers, totals update
  live; selling more than tracked stock shows a warning (item, stock vs
  quantity entered) and asks "proceed anyway?" — confirming creates the
  bill and stock goes to 0, cancelling returns to the form with quantities
  kept; double-clicking "Create Bill" cannot create a duplicate bill
- GST handling — 5% total by default, split equally into CGST + SGST,
  discount applied before tax (change `GST_RATE` at the top of `app.py`)
- Optional discount (percentage) on the bill
- Auto bill numbers that reset daily, date/time in IST, unique even when
  several bills are created at the same moment
- Printable receipt-style bill with your business profile (name, address,
  phone, GSTIN — set on the Business page)
- Bill history by date with a daily total, and a **Print button on every
  bill** (also in each customer's purchase history) that reprints the exact
  same receipt — same bill number and totals, read-only
- **Void/cancel a bill** — stock actually deducted is restored (an
  oversold bill restores only what was in stock) and the bill stops counting
  in sales and customer totals, but stays visible as "Cancelled" in history
- Customers with purchase history, sales summary (today / overall / 7 days)
- **One-click DB backup download** and **CSV export of all bills**
  (header buttons / Business page)
- Existing `billing.db` files from older versions keep working — the app
  migrates them automatically on startup

## 2. GitHub Pages version (browser-only demo)

Live demo: https://shubhranillayek.github.io/billdesk/

The same screens and billing flow, written in plain HTML/CSS/JavaScript
(the `docs/` folder). There is no server — **all data stays in your own
browser** using `localStorage`. Good for trying the app or for a single
counter device; use the Flask version when you need data stored on your own
machine/server with login, stock safety and manual backups.

## What a v2 could add

- Table management and running orders
- KOT (Kitchen Order Ticket) printing
- Payment modes and split payments (cash / UPI / card)
- Day-end and monthly sales reports
- Separate staff accounts (today there is one shared admin login)
- GST reports for filing

---

Built by [Shubhranil Layek](https://shubhranillayek.github.io/). I wrote about why I built it here: [Why I Built BillDesk: Billing Software for Small Shops in India](https://shubhranillayek.github.io/blog/why-i-built-billing-software-small-shops-billdesk/)
