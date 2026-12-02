# BillDesk — Restaurant & Cafe Billing System

A simple billing system for restaurants and cafes: manage your menu, create
bills in seconds, with GST split into CGST + SGST, optional discount, printable
receipts and a full bill history.

This project has **two versions** of the same app:

## 1. Flask version (server, SQLite) — the real product

Runs on your own computer/server. Data is stored in a SQLite database file
(`billing.db`), so bills and menu items are saved properly and shared across
devices on the same network.

**Run it:**

```bash
pip install -r requirements.txt
python app.py
```

Then open http://127.0.0.1:5000

**Features**

- Menu item management — add, edit, delete items with name, category and price
- New bill screen — pick items and quantities, totals update live
- GST handling — 5% total by default, split equally into CGST + SGST
  (change `GST_RATE` at the top of `app.py`)
- Optional discount (percentage) on the bill
- Auto bill numbers that reset daily, date/time in IST
- Printable receipt-style bill with your business name
  (change `BUSINESS_NAME` at the top of `app.py`)
- Bill history by date, with view/reprint and a daily total summary

## 2. GitHub Pages version (browser-only demo)

Live demo: https://shubhranillayek.github.io/billdesk/

The same screens and billing flow, written in plain HTML/CSS/JavaScript
(the `docs/` folder). There is no server — **all data stays in your own
browser** using `localStorage`. Good for trying the app or for a single
counter device; use the Flask version when you need shared, backed-up data.

## What a v2 could add

- Table management and running orders
- KOT (Kitchen Order Ticket) printing
- Payment modes and split payments (cash / UPI / card)
- Day-end and monthly sales reports
- User login for staff
- GST reports for filing
