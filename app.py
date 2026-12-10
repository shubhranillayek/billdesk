"""Restaurant & Cafe Billing System — MVP.

Run:  python app.py
Then open http://127.0.0.1:5000

Features: new bill with +/- qty steppers, GST 5% (CGST 2.5% + SGST 2.5%),
discount, auto bill number, printable receipt, inventory with optional
stock tracking, customers with purchase history, sales summary, and a
business profile (name / address / phone / GSTIN) shown on receipts.

Backward compatible: existing billing.db files keep working — init_db()
creates any missing tables and adds new columns only if they are missing.
"""

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, g, redirect, render_template, request, url_for

# ---------------------------------------------------------------------------
# Config — change these in one place
# ---------------------------------------------------------------------------
BUSINESS_NAME = "My Restaurant"          # fallback if no profile is saved
GST_RATE = 5.0                            # total GST % for restaurant billing
                                          # (split equally into CGST + SGST)
DB_PATH = Path(__file__).with_name("billing.db")
IST = ZoneInfo("Asia/Kolkata")

# settings-table keys for the business profile
BUSINESS_KEYS = ("business_name", "business_address",
                 "business_phone", "business_gstin")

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


def _add_column_if_missing(db, table, column, col_type):
    """Idempotent migration: add `column` to `table` only if absent."""
    existing = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS items (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            name     TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'General',
            price    REAL NOT NULL,
            stock    INTEGER               -- NULL = stock not tracked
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
            grand_total     REAL NOT NULL,
            customer_name   TEXT,
            customer_phone  TEXT
        );
        CREATE TABLE IF NOT EXISTS bill_items (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_id  INTEGER NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
            name     TEXT NOT NULL,
            price    REAL NOT NULL,
            qty      INTEGER NOT NULL,
            amount   REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    # Migrations for billing.db files created by older versions.
    _add_column_if_missing(db, "items", "stock", "INTEGER")
    _add_column_if_missing(db, "bills", "customer_name", "TEXT")
    _add_column_if_missing(db, "bills", "customer_phone", "TEXT")
    db.commit()
    db.close()


@app.before_request
def ensure_db():
    # Cheap and idempotent; guarantees tables/migrations exist even when the
    # app is started via `flask run` or a WSGI server instead of __main__.
    init_db()


# ---------------------------------------------------------------------------
# Business profile (settings table)
# ---------------------------------------------------------------------------
def get_business_profile(db=None):
    """Return {'name', 'address', 'phone', 'gstin'} with safe fallbacks."""
    profile = {"name": BUSINESS_NAME, "address": "", "phone": "", "gstin": ""}
    try:
        db = db or get_db()
        rows = db.execute(
            "SELECT key, value FROM settings WHERE key IN (?, ?, ?, ?)",
            BUSINESS_KEYS,
        ).fetchall()
    except sqlite3.Error:
        return profile
    saved = {row["key"]: (row["value"] or "").strip() for row in rows}
    if saved.get("business_name"):
        profile["name"] = saved["business_name"]
    profile["address"] = saved.get("business_address", "")
    profile["phone"] = saved.get("business_phone", "")
    profile["gstin"] = saved.get("business_gstin", "")
    return profile


@app.context_processor
def inject_business():
    profile = get_business_profile()
    # business_name kept for backward compatibility with older templates.
    return {"business": profile, "business_name": profile["name"]}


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


def parse_stock(raw):
    """Blank/invalid stock field -> None (not tracked); else int >= 0."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return max(int(raw), 0)
    except ValueError:
        return None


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
    try:
        discount_pct = float(request.form.get("discount_pct") or 0)
    except ValueError:
        discount_pct = 0.0
    discount_pct = min(max(discount_pct, 0.0), 100.0)
    customer_name = (request.form.get("customer_name") or "").strip() or None
    customer_phone = (request.form.get("customer_phone") or "").strip() or None

    lines = []
    for iid in item_ids:
        qty = request.form.get(f"qty_{iid}", type=int, default=0)
        if qty and qty > 0:
            item = db.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone()
            if item:
                lines.append(
                    {
                        "item_id": item["id"],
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
               grand_total, customer_name, customer_phone)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
            customer_name,
            customer_phone,
        ),
    )
    bill_id = cur.lastrowid
    db.executemany(
        "INSERT INTO bill_items (bill_id, name, price, qty, amount) VALUES (?, ?, ?, ?, ?)",
        [(bill_id, l["name"], l["price"], l["qty"], l["amount"]) for l in lines],
    )
    # Decrease tracked stock by qty sold (never below 0; NULL stays NULL).
    for l in lines:
        db.execute(
            "UPDATE items SET stock = MAX(stock - ?, 0) "
            "WHERE id = ? AND stock IS NOT NULL",
            (l["qty"], l["item_id"]),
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
    return render_template("bill.html", bill=bill, lines=lines)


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
# Routes — inventory (menu items + optional stock)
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
    stock = parse_stock(request.form.get("stock"))
    if name and price is not None:
        db = get_db()
        db.execute(
            "INSERT INTO items (name, category, price, stock) VALUES (?, ?, ?, ?)",
            (name, category, price, stock),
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
    stock = parse_stock(request.form.get("stock"))
    if name and price is not None:
        db = get_db()
        db.execute(
            "UPDATE items SET name = ?, category = ?, price = ?, stock = ? "
            "WHERE id = ?",
            (name, category, price, stock, item_id),
        )
        db.commit()
    return redirect(url_for("items_list"))


@app.route("/items/<int:item_id>/delete", methods=["POST"])
def delete_item(item_id):
    db = get_db()
    db.execute("DELETE FROM items WHERE id = ?", (item_id,))
    db.commit()
    return redirect(url_for("items_list"))


# ---------------------------------------------------------------------------
# Routes — customers
# ---------------------------------------------------------------------------
def _customer_key(name, phone):
    """Group bills by phone, else by name, else one walk-in bucket."""
    phone = (phone or "").strip()
    name = (name or "").strip()
    if phone:
        return ("phone", phone)
    if name:
        return ("name", name.lower())
    return ("walkin", "")


@app.route("/customers")
def customers():
    db = get_db()
    bills = db.execute(
        "SELECT * FROM bills ORDER BY created_at DESC, id DESC"
    ).fetchall()
    grouped = {}
    for b in bills:
        kind, key = _customer_key(b["customer_name"], b["customer_phone"])
        entry = grouped.get((kind, key))
        if entry is None:
            # First bill seen is the most recent (list is newest-first).
            entry = {
                "kind": kind,
                "key": key,
                "name": (b["customer_name"] or "").strip(),
                "phone": (b["customer_phone"] or "").strip(),
                "total_spent": 0.0,
                "bill_count": 0,
                "last_visit": b["created_at"],
            }
            grouped[(kind, key)] = entry
        if not entry["name"] and (b["customer_name"] or "").strip():
            entry["name"] = b["customer_name"].strip()
        entry["total_spent"] = round(entry["total_spent"] + b["grand_total"], 2)
        entry["bill_count"] += 1
    customer_list = sorted(
        grouped.values(), key=lambda c: c["last_visit"], reverse=True
    )
    return render_template(
        "customers.html", customers=customer_list,
        detail=None, detail_bills=None,
    )


@app.route("/customers/detail")
def customer_detail():
    db = get_db()
    phone = (request.args.get("phone") or "").strip()
    name = (request.args.get("name") or "").strip()
    if phone:
        bills = db.execute(
            "SELECT * FROM bills WHERE TRIM(COALESCE(customer_phone, '')) = ? "
            "ORDER BY created_at DESC, id DESC",
            (phone,),
        ).fetchall()
        display_name = next(
            ((b["customer_name"] or "").strip() for b in bills
             if (b["customer_name"] or "").strip()),
            "",
        )
        detail = {"name": display_name, "phone": phone, "walkin": False}
    elif name:
        bills = db.execute(
            "SELECT * FROM bills "
            "WHERE TRIM(COALESCE(customer_phone, '')) = '' "
            "AND LOWER(TRIM(COALESCE(customer_name, ''))) = LOWER(?) "
            "ORDER BY created_at DESC, id DESC",
            (name,),
        ).fetchall()
        display_name = next(
            ((b["customer_name"] or "").strip() for b in bills
             if (b["customer_name"] or "").strip()),
            name,
        )
        detail = {"name": display_name, "phone": "", "walkin": False}
    else:
        bills = db.execute(
            "SELECT * FROM bills "
            "WHERE TRIM(COALESCE(customer_phone, '')) = '' "
            "AND TRIM(COALESCE(customer_name, '')) = '' "
            "ORDER BY created_at DESC, id DESC"
        ).fetchall()
        detail = {"name": "", "phone": "", "walkin": True}

    detail_bills = []
    for b in bills:
        items = db.execute(
            "SELECT * FROM bill_items WHERE bill_id = ? ORDER BY id", (b["id"],)
        ).fetchall()
        detail_bills.append({"bill": b, "items": items})
    detail["total_spent"] = round(sum(b["grand_total"] for b in bills), 2)
    detail["bill_count"] = len(bills)
    return render_template(
        "customers.html", customers=None,
        detail=detail, detail_bills=detail_bills,
    )


# ---------------------------------------------------------------------------
# Routes — sales
# ---------------------------------------------------------------------------
@app.route("/sales")
def sales():
    db = get_db()
    today = now_ist().date()
    today_str = today.strftime("%Y-%m-%d")

    row = db.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(grand_total), 0) AS total "
        "FROM bills WHERE bill_date = ?",
        (today_str,),
    ).fetchone()
    today_stats = {"count": row["c"], "total": round(row["total"], 2)}

    row = db.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(grand_total), 0) AS total FROM bills"
    ).fetchone()
    overall_stats = {"count": row["c"], "total": round(row["total"], 2)}

    start = today - timedelta(days=6)
    rows = db.execute(
        "SELECT bill_date, COUNT(*) AS c, COALESCE(SUM(grand_total), 0) AS total "
        "FROM bills WHERE bill_date >= ? GROUP BY bill_date",
        (start.strftime("%Y-%m-%d"),),
    ).fetchall()
    by_date = {r["bill_date"]: r for r in rows}
    last_7_days = []
    for offset in range(6, -1, -1):
        day = today - timedelta(days=offset)
        day_str = day.strftime("%Y-%m-%d")
        r = by_date.get(day_str)
        last_7_days.append(
            {
                "date": day_str,
                "count": r["c"] if r else 0,
                "total": round(r["total"], 2) if r else 0.0,
            }
        )
    return render_template(
        "sales.html",
        today=today_str,
        today_stats=today_stats,
        overall_stats=overall_stats,
        last_7_days=last_7_days,
    )


# ---------------------------------------------------------------------------
# Routes — business profile
# ---------------------------------------------------------------------------
@app.route("/business", methods=["GET", "POST"])
def business():
    db = get_db()
    if request.method == "POST":
        values = {
            "business_name": (request.form.get("business_name") or "").strip(),
            "business_address": (request.form.get("business_address") or "").strip(),
            "business_phone": (request.form.get("business_phone") or "").strip(),
            "business_gstin": (request.form.get("business_gstin") or "").strip(),
        }
        db.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            list(values.items()),
        )
        db.commit()
        return redirect(url_for("business", saved=1))
    return render_template(
        "business.html", saved=request.args.get("saved") == "1"
    )


if __name__ == "__main__":
    init_db()
    app.run(host="127.0.0.1", port=5000, debug=True)
