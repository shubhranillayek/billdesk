"""Restaurant & Cafe Billing System — MVP.

Run:  python app.py
Then open http://127.0.0.1:5000
"""

import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, g, redirect, render_template, request, url_for

# ---------------------------------------------------------------------------
# Config — change these in one place
# ---------------------------------------------------------------------------
BUSINESS_NAME = "My Restaurant"          # shown on printed bills
GST_RATE = 5.0                            # total GST % for restaurant billing
                                          # (split equally into CGST + SGST)
DB_PATH = Path(__file__).with_name("billing.db")
IST = ZoneInfo("Asia/Kolkata")

app = Flask(__name__)


def now_ist():
    return datetime.now(IST)


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS items (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            name     TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'General',
            price    REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bills (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_no         TEXT NOT NULL,
            bill_date       TEXT NOT NULL,          -- YYYY-MM-DD (IST)
            created_at      TEXT NOT NULL,          -- full timestamp (IST)
            subtotal        REAL NOT NULL,
            discount_pct    REAL NOT NULL DEFAULT 0,
            discount_amt    REAL NOT NULL DEFAULT 0,
            taxable         REAL NOT NULL,
            cgst            REAL NOT NULL,
            sgst            REAL NOT NULL,
            gst_rate        REAL NOT NULL,
            grand_total     REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bill_items (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_id  INTEGER NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
            name     TEXT NOT NULL,
            price    REAL NOT NULL,
            qty      INTEGER NOT NULL,
            amount   REAL NOT NULL
        );
        """
    )
    db.commit()
    db.close()


# ---------------------------------------------------------------------------
# Billing math
# ---------------------------------------------------------------------------
def compute_totals(lines, discount_pct):
    """lines: list of dicts with price & qty. Returns totals dict."""
    subtotal = round(sum(l["price"] * l["qty"] for l in lines), 2)
    discount_amt = round(subtotal * discount_pct / 100.0, 2)
    taxable = round(subtotal - discount_amt, 2)
    gst = round(taxable * GST_RATE / 100.0, 2)
    cgst = round(gst / 2, 2)
    sgst = round(gst - cgst, 2)  # keeps cgst + sgst == gst exactly
    grand_total = round(taxable + gst, 2)
    return {
        "subtotal": subtotal,
        "discount_amt": discount_amt,
        "taxable": taxable,
        "cgst": cgst,
        "sgst": sgst,
        "grand_total": grand_total,
    }


# ---------------------------------------------------------------------------
# Routes — home / new bill
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    db = get_db()
    items = db.execute("SELECT * FROM items ORDER BY category, name").fetchall()
    return render_template("new_bill.html", items=items, gst_rate=GST_RATE)


@app.route("/bills/create", methods=["POST"])
def create_bill():
    db = get_db()
    item_ids = request.form.getlist("item_id")
    discount_pct = float(request.form.get("discount_pct") or 0)

    lines = []
    for iid in item_ids:
        qty = request.form.get(f"qty_{iid}", type=int, default=0)
        if qty and qty > 0:
            item = db.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone()
            if item:
                lines.append(
                    {
                        "name": item["name"],
                        "price": item["price"],
                        "qty": qty,
                        "amount": round(item["price"] * qty, 2),
                    }
                )
    if not lines:
        return redirect(url_for("index"))

    totals = compute_totals(lines, discount_pct)
    now = now_ist()
    bill_date = now.strftime("%Y-%m-%d")
    created_at = now.strftime("%Y-%m-%d %H:%M:%S")

    count_today = db.execute(
        "SELECT COUNT(*) AS c FROM bills WHERE bill_date = ?", (bill_date,)
    ).fetchone()["c"]
    bill_no = f"{now.strftime('%Y%m%d')}-{(count_today + 1):03d}"

    cur = db.execute(
        """INSERT INTO bills (bill_no, bill_date, created_at, subtotal,
               discount_pct, discount_amt, taxable, cgst, sgst, gst_rate,
               grand_total)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            bill_no,
            bill_date,
            created_at,
            totals["subtotal"],
            discount_pct,
            totals["discount_amt"],
            totals["taxable"],
            totals["cgst"],
            totals["sgst"],
            GST_RATE,
            totals["grand_total"],
        ),
    )
    bill_id = cur.lastrowid
    db.executemany(
        "INSERT INTO bill_items (bill_id, name, price, qty, amount) VALUES (?, ?, ?, ?, ?)",
        [(bill_id, l["name"], l["price"], l["qty"], l["amount"]) for l in lines],
    )
    db.commit()
    return redirect(url_for("view_bill", bill_id=bill_id))


@app.route("/bills/<int:bill_id>")
def view_bill(bill_id):
    db = get_db()
    bill = db.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone()
    if bill is None:
        return redirect(url_for("history"))
    lines = db.execute(
        "SELECT * FROM bill_items WHERE bill_id = ?", (bill_id,)
    ).fetchall()
    return render_template(
        "bill.html", bill=bill, lines=lines, business_name=BUSINESS_NAME
    )


@app.route("/history")
def history():
    db = get_db()
    date_filter = request.args.get("date") or now_ist().strftime("%Y-%m-%d")
    bills = db.execute(
        "SELECT * FROM bills WHERE bill_date = ? ORDER BY id DESC", (date_filter,)
    ).fetchall()
    day_total = round(sum(b["grand_total"] for b in bills), 2)
    return render_template(
        "history.html", bills=bills, date_filter=date_filter, day_total=day_total
    )


# ---------------------------------------------------------------------------
# Routes — menu item management
# ---------------------------------------------------------------------------
@app.route("/items")
def items_list():
    db = get_db()
    items = db.execute("SELECT * FROM items ORDER BY category, name").fetchall()
    return render_template("items.html", items=items, edit_item=None)


@app.route("/items/add", methods=["POST"])
def add_item():
    name = (request.form.get("name") or "").strip()
    category = (request.form.get("category") or "General").strip() or "General"
    price = request.form.get("price", type=float)
    if name and price is not None:
        db = get_db()
        db.execute(
            "INSERT INTO items (name, category, price) VALUES (?, ?, ?)",
            (name, category, price),
        )
        db.commit()
    return redirect(url_for("items_list"))


@app.route("/items/<int:item_id>/edit")
def edit_item(item_id):
    db = get_db()
    items = db.execute("SELECT * FROM items ORDER BY category, name").fetchall()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    return render_template("items.html", items=items, edit_item=item)


@app.route("/items/<int:item_id>/update", methods=["POST"])
def update_item(item_id):
    name = (request.form.get("name") or "").strip()
    category = (request.form.get("category") or "General").strip() or "General"
    price = request.form.get("price", type=float)
    if name and price is not None:
        db = get_db()
        db.execute(
            "UPDATE items SET name = ?, category = ?, price = ? WHERE id = ?",
            (name, category, price, item_id),
        )
        db.commit()
    return redirect(url_for("items_list"))


@app.route("/items/<int:item_id>/delete", methods=["POST"])
def delete_item(item_id):
    db = get_db()
    db.execute("DELETE FROM items WHERE id = ?", (item_id,))
    db.commit()
    return redirect(url_for("items_list"))


if __name__ == "__main__":
    init_db()
    app.run(host="127.0.0.1", port=5000, debug=True)
