"""Restaurant & Cafe Billing System — Flask + SQLite.

Run (production, via waitress):
    pip install -r requirements.txt
    python app.py
Then open http://127.0.0.1:5000

First run: the app shows a setup screen where the OWNER chooses their own
admin password. No default owner password exists and none is hardcoded;
the owner password is stored only as a salted hash (werkzeug) in the
database. Alongside it there is a built-in DEMO account (username
"admin", password shown on the login page itself) so anyone can try the
software immediately without setup. The demo password is public by
design — it is not a secret and must never be used to protect real shop
data; create the personal owner account for real use.

Environment variables:
    BILLDESK_DB          Path to the SQLite file
                         (default: billing.db next to this file)
    BILLDESK_SECRET_KEY  Flask session secret. Set a long random value so
                         logins survive restarts. If unset, a random key is
                         generated per start (everyone must log in again
                         after a restart). Never commit a real value.
    BILLDESK_HOST        Bind address (default 127.0.0.1 = this computer
                         only). Set 0.0.0.0 to share on your LAN — see
                         README for the security warning (plain HTTP).
    BILLDESK_PORT        Port (default 5000).

Features: new bill with +/- qty steppers, GST 5% (CGST 2.5% + SGST 2.5%),
discount, auto bill number, printable receipt, inventory with optional
stock tracking, customers with purchase history, sales summary, business
profile, bill void/cancel with stock restore, one-click database backup
download and CSV export of bills.

Oversell: billing more than the tracked stock shows a warning naming the
item(s), stock available vs quantity requested, and asks whether to
proceed anyway. Confirming creates the bill and clamps stock to 0 (never
negative); cancelling returns to the billing form with quantities kept.
Voiding an oversold bill restores only what was actually deducted
(recorded per line in bill_items.stock_deducted), so stock 3 / sold 5 /
void puts stock back to 3, not 5.

Reprint: every bill in Bill History (and in a customer's purchase
history) has a Print button opening GET /bills/<id>/reprint — the same
receipt, auto-printing, login-required, read-only. Cancelled bills
reprint with the CANCELLED stamp.

Backward compatible: existing billing.db files keep working — init_db()
runs once at startup, creates any missing tables, adds new columns only
if they are missing, and de-duplicates any legacy duplicate bill numbers
before adding the UNIQUE index.
"""

import csv
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import sqlite3
import tempfile
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import (Flask, Response, abort, flash, g, redirect,
                   render_template, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------------------
# Config — change these in one place
# ---------------------------------------------------------------------------
BUSINESS_NAME = "My Restaurant"          # fallback if no profile is saved
GST_RATE = 5.0                            # total GST % for restaurant billing
                                          # (split equally into CGST + SGST)
IST = ZoneInfo("Asia/Kolkata")

# Validation caps
MAX_NAME_LEN = 100
MAX_CATEGORY_LEN = 50
MAX_ADDRESS_LEN = 300
MAX_PRICE = 10_000_000
MAX_QTY = 9999
MAX_STOCK = 999_999

# settings-table keys for the business profile
BUSINESS_KEYS = ("business_name", "business_address",
                 "business_phone", "business_gstin")
ADMIN_HASH_KEY = "admin_password_hash"

# Built-in demo account: works immediately on a fresh install, credentials
# are displayed on the login page on purpose (demo only, not a secret).
# The personal/owner account is separate — the owner sets that password
# themselves on the first-run setup screen.
DEMO_USERNAME = "admin"
DEMO_PASSWORD = "demo-8875"
DEMO_HASH_KEY = "demo_password_hash"

PHONE_RE = re.compile(r"^\+?\d{7,15}$")
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

app = Flask(__name__)
_secret = os.environ.get("BILLDESK_SECRET_KEY")
if not _secret:
    _secret = secrets.token_hex(32)
    print("WARNING: BILLDESK_SECRET_KEY not set — using a random per-start "
          "key; logins will reset on restart. Set it in production.")
app.secret_key = _secret
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)


def db_path():
    """SQLite file location; BILLDESK_DB env var overrides the default."""
    env = os.environ.get("BILLDESK_DB")
    if env:
        return Path(env).expanduser()
    return Path(__file__).with_name("billing.db")


def now_ist():
    return datetime.now(IST)


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
def _connect():
    path = db_path()
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def get_db():
    if "db" not in g:
        g.db = _connect()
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


def _dedupe_bill_numbers(db):
    """Legacy DBs may contain duplicate bill_no values (old COUNT(*)+1 race).

    Keep the earliest bill's number; rename later duplicates with an
    -R<rowid> suffix so the UNIQUE index can be created without data loss.
    """
    dupes = db.execute(
        "SELECT bill_no FROM bills GROUP BY bill_no HAVING COUNT(*) > 1"
    ).fetchall()
    for (bill_no,) in dupes:
        rows = db.execute(
            "SELECT id FROM bills WHERE bill_no = ? ORDER BY id", (bill_no,)
        ).fetchall()
        for (row_id,) in rows[1:]:
            db.execute(
                "UPDATE bills SET bill_no = ? WHERE id = ?",
                (f"{bill_no}-R{row_id}", row_id),
            )


def init_db():
    """Create/migrate schema. Called ONCE at startup (module load below),
    never per request."""
    db = _connect()
    try:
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
                bill_no         TEXT NOT NULL UNIQUE,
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
                customer_phone  TEXT,
                cancelled       INTEGER NOT NULL DEFAULT 0,
                cancelled_at    TEXT,
                idempotency_key TEXT UNIQUE
            );
            CREATE TABLE IF NOT EXISTS bill_items (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                bill_id  INTEGER NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
                item_id  INTEGER,              -- NULL on pre-migration rows
                name     TEXT NOT NULL,
                price    REAL NOT NULL,
                qty      INTEGER NOT NULL,
                amount   REAL NOT NULL,
                stock_deducted INTEGER  -- units actually taken from stock
                                        -- (min(qty, stock) on oversell,
                                        -- 0 for untracked, NULL = legacy)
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
        _add_column_if_missing(db, "bills", "cancelled",
                               "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(db, "bills", "cancelled_at", "TEXT")
        _add_column_if_missing(db, "bills", "idempotency_key", "TEXT")
        _add_column_if_missing(db, "bill_items", "item_id", "INTEGER")
        _add_column_if_missing(db, "bill_items", "stock_deducted", "INTEGER")
        _dedupe_bill_numbers(db)
        db.executescript(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_bills_bill_no
                ON bills(bill_no);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_bills_idempotency
                ON bills(idempotency_key) WHERE idempotency_key IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_bills_bill_date
                ON bills(bill_date);
            CREATE INDEX IF NOT EXISTS idx_bill_items_bill_id
                ON bill_items(bill_id);
            CREATE INDEX IF NOT EXISTS idx_bills_customer_phone
                ON bills(customer_phone);
            CREATE INDEX IF NOT EXISTS idx_bills_customer_name
                ON bills(customer_name);
            """
        )
        # Seed the demo account (hashed, like the owner password). The
        # demo credentials are shown on the login page by design.
        db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            (DEMO_HASH_KEY, generate_password_hash(DEMO_PASSWORD)),
        )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Auth (owner-set password + built-in demo account) + CSRF
# ---------------------------------------------------------------------------
def _admin_hash(db=None):
    try:
        db = db or get_db()
        row = db.execute(
            "SELECT value FROM settings WHERE key = ?", (ADMIN_HASH_KEY,)
        ).fetchone()
    except sqlite3.Error:
        return None
    return row["value"] if row and row["value"] else None


def _demo_hash(db=None):
    """Hash of the built-in demo password, seeded on first use if missing
    (init_db also seeds it at startup; this covers older databases)."""
    try:
        db = db or get_db()
        row = db.execute(
            "SELECT value FROM settings WHERE key = ?", (DEMO_HASH_KEY,)
        ).fetchone()
        if row and row["value"]:
            return row["value"]
        db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            (DEMO_HASH_KEY, generate_password_hash(DEMO_PASSWORD)),
        )
        row = db.execute(
            "SELECT value FROM settings WHERE key = ?", (DEMO_HASH_KEY,)
        ).fetchone()
    except sqlite3.Error:
        return None
    return row["value"] if row and row["value"] else None


def _auth_context():
    """Demo credentials are public by design — shown on the login page."""
    return {
        "demo_username": DEMO_USERNAME,
        "demo_password": DEMO_PASSWORD,
        "owner_set": _admin_hash() is not None,
    }


def _render_login(status=200):
    return render_template("login.html", **_auth_context()), status


def _render_setup(status=200):
    return render_template("setup.html", **_auth_context()), status


def _csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


@app.before_request
def guard():
    # CSRF: every POST must carry the session token.
    if request.method == "POST":
        sent = request.form.get("csrf_token") or ""
        expected = session.get("csrf_token") or ""
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400, "CSRF validation failed. Go back, reload the page, "
                       "and try again.")
    endpoint = request.endpoint
    if endpoint in (None, "static"):
        return None
    if _admin_hash() is None:
        # Fresh install, no personal account yet: the owner can create
        # one on the setup screen, or anyone can use the demo login
        # right away. A demo session may use the app (and still open
        # setup later to create the personal account).
        if endpoint == "login" and session.get("logged_in"):
            return redirect(url_for("index"))
        if endpoint in ("setup", "login"):
            return None
        if session.get("logged_in"):
            return None
        return redirect(url_for("setup"))
    if endpoint == "setup":
        return redirect(url_for("login"))
    if endpoint == "login":
        if session.get("logged_in"):
            return redirect(url_for("index"))
        return None
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    return None


@app.context_processor
def inject_globals():
    profile = get_business_profile()
    return {
        "business": profile,
        "business_name": profile["name"],  # backward compat
        "csrf_token": _csrf_token(),
        "logged_in": bool(session.get("logged_in")),
        "account": session.get("account"),
    }


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if request.method == "POST":
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""
        if len(password) < 8:
            flash("Password must be at least 8 characters.", "error")
            return _render_setup(400)
        if password != confirm:
            flash("Passwords do not match. Try again.", "error")
            return _render_setup(400)
        db = get_db()
        # Re-check inside the write so a race cannot overwrite the password.
        db.execute("BEGIN IMMEDIATE")
        try:
            if _admin_hash(db) is not None:
                db.execute("ROLLBACK")
                return redirect(url_for("login"))
            db.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)",
                (ADMIN_HASH_KEY, generate_password_hash(password)),
            )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        session.clear()
        session["logged_in"] = True
        session["account"] = "owner"
        _csrf_token()
        flash("Admin password set. You are logged in.", "success")
        return redirect(url_for("index"))
    return _render_setup()


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password") or ""
        if username == DEMO_USERNAME:
            stored, account = _demo_hash(), "demo"
        elif username in ("", "owner"):
            # Personal/owner account: password set by the owner at setup.
            stored, account = _admin_hash(), "owner"
        else:
            stored, account = None, None
        if stored and check_password_hash(stored, password):
            session.clear()
            session["logged_in"] = True
            session["account"] = account
            _csrf_token()
            return redirect(url_for("index"))
        flash("Wrong password.", "error")
        return _render_login(401)
    return _render_login()


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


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


# ---------------------------------------------------------------------------
# Validation helpers — every failure is a VISIBLE flash error, never a
# silent redirect that looks like success.
# ---------------------------------------------------------------------------
def valid_phone(raw):
    """Empty is allowed (optional field); otherwise 7-15 digits, optional +."""
    if not raw:
        return True
    return bool(PHONE_RE.match(re.sub(r"[\s-]", "", raw)))


def valid_gstin(raw):
    if not raw:
        return True
    return bool(GSTIN_RE.match(raw.strip().upper()))


def parse_price(raw):
    """Return (price, error). Price must be a finite number > 0."""
    try:
        price = float(raw)
    except (TypeError, ValueError):
        return None, "Price must be a number."
    if not math.isfinite(price):
        return None, "Price must be a finite number (not infinity/NaN)."
    if price <= 0:
        return None, "Price must be greater than 0."
    if price > MAX_PRICE:
        return None, f"Price is too large (max ₹{MAX_PRICE:,})."
    return round(price, 2), None


def parse_stock(raw):
    """Return (stock_or_None, error). Blank = not tracked."""
    raw = (raw or "").strip()
    if not raw:
        return None, None
    try:
        stock = int(raw)
    except ValueError:
        return None, "Stock must be a whole number, or blank if not tracked."
    if stock < 0 or stock > MAX_STOCK:
        return None, f"Stock must be between 0 and {MAX_STOCK:,}."
    return stock, None


def validate_item_form(form):
    """Return (values_dict, [errors])."""
    errors = []
    name = (form.get("name") or "").strip()
    category = (form.get("category") or "General").strip() or "General"
    if not name:
        errors.append("Item name is required.")
    elif len(name) > MAX_NAME_LEN:
        errors.append(f"Item name is too long (max {MAX_NAME_LEN} characters).")
    if len(category) > MAX_CATEGORY_LEN:
        errors.append(
            f"Category is too long (max {MAX_CATEGORY_LEN} characters).")
    price, err = parse_price(form.get("price"))
    if err:
        errors.append(err)
    stock, err = parse_stock(form.get("stock"))
    if err:
        errors.append(err)
    return {"name": name, "category": category, "price": price,
            "stock": stock}, errors


def fail(errors, endpoint, **kwargs):
    for e in errors:
        flash(e, "error")
    return redirect(url_for(endpoint, **kwargs))


# ---------------------------------------------------------------------------
# Billing math
# ---------------------------------------------------------------------------
def compute_totals(lines, discount_pct):
    """lines: list of dicts with price & qty. Returns totals dict.
    Discount is applied BEFORE tax; GST 5% splits CGST/SGST exactly."""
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


def _next_bill_no(db, now, bill_date):
    """Next daily sequence. MUST be called inside BEGIN IMMEDIATE so two
    simultaneous bills cannot pick the same number (UNIQUE index is the
    backstop). Uses MAX sequence, not COUNT, so gaps cannot collide."""
    prefix = now.strftime("%Y%m%d") + "-"
    rows = db.execute(
        "SELECT bill_no FROM bills WHERE bill_date = ?", (bill_date,)
    ).fetchall()
    max_seq = 0
    for r in rows:
        bill_no = r["bill_no"]
        if bill_no.startswith(prefix):
            suffix = bill_no[len(prefix):].split("-")[0]
            if suffix.isdigit():
                max_seq = max(max_seq, int(suffix))
    return f"{prefix}{(max_seq + 1):03d}"


# ---------------------------------------------------------------------------
# Oversell confirmation — the warning page carries the submitted bill in
# hidden fields, HMAC-signed with the app secret. The confirm POST only
# counts as "user saw this exact warning and agreed" if the signature
# still matches the submitted data, so quantities/discount/customer
# cannot be altered after the warning without seeing a fresh warning.
# All normal validation re-runs on the confirm POST regardless.
# ---------------------------------------------------------------------------
def _oversell_signature(wanted, discount_pct, customer_name,
                        customer_phone, idempotency_key, warned):
    payload = json.dumps({
        "items": sorted([iid, qty] for iid, qty in wanted.items()),
        "discount_pct": discount_pct,
        "customer_name": customer_name or "",
        "customer_phone": customer_phone or "",
        "idempotency_key": idempotency_key,
        "warned": warned,
    }, sort_keys=True, separators=(",", ":"))
    return hmac.new(app.secret_key.encode(), payload.encode(),
                    hashlib.sha256).hexdigest()


def _parse_warned(raw):
    """'item_id:stock:qty,item_id:stock:qty' -> {item_id: (stock, qty)}.
    Any malformed value returns {} (= no valid warning was shown)."""
    warned = {}
    for part in (raw or "").split(","):
        bits = part.strip().split(":")
        if len(bits) != 3:
            return {}
        try:
            iid, stock, qty = (int(b) for b in bits)
        except ValueError:
            return {}
        warned[iid] = (stock, qty)
    return warned


def _render_oversell_confirm(oversells, lines, wanted, discount_pct,
                             customer_name, customer_phone,
                             idempotency_key):
    """Warning page: no bill created, stock untouched. Confirm re-POSTs
    the same data + oversell_confirmed flag + signature to create_bill;
    Cancel POSTs to oversell_cancel and lands back on the billing form
    with quantities preserved."""
    warned = ",".join(
        f"{o['item_id']}:{o['stock']}:{o['qty']}"
        for o in sorted(oversells, key=lambda o: o["item_id"]))
    signature = _oversell_signature(
        wanted, discount_pct, customer_name, customer_phone,
        idempotency_key, warned)
    return render_template(
        "oversell_confirm.html",
        oversells=oversells,
        totals=compute_totals(lines, discount_pct),
        discount_pct=discount_pct,
        customer_name=customer_name or "",
        customer_phone=customer_phone or "",
        idempotency_key=idempotency_key,
        wanted=sorted(wanted.items()),
        oversell_warned=warned,
        oversell_signature=signature,
    )


# ---------------------------------------------------------------------------
# Routes — home / new bill
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    db = get_db()
    items = db.execute("SELECT * FROM items ORDER BY category, name").fetchall()
    return render_template(
        "new_bill.html", items=items, gst_rate=GST_RATE,
        idempotency_key=uuid.uuid4().hex, prefill=None,
    )


@app.route("/bills/create", methods=["POST"])
def create_bill():
    db = get_db()
    errors = []

    # Discount: finite, 0-100. No silent clamping.
    raw_discount = (request.form.get("discount_pct") or "0").strip() or "0"
    try:
        discount_pct = float(raw_discount)
        if not math.isfinite(discount_pct):
            raise ValueError
    except ValueError:
        discount_pct = 0.0
        errors.append("Discount % must be a finite number between 0 and 100.")
    else:
        if discount_pct < 0 or discount_pct > 100:
            errors.append("Discount % must be between 0 and 100.")

    customer_name = (request.form.get("customer_name") or "").strip() or None
    customer_phone = (request.form.get("customer_phone") or "").strip() or None
    if customer_name and len(customer_name) > MAX_NAME_LEN:
        errors.append(
            f"Customer name is too long (max {MAX_NAME_LEN} characters).")
    if customer_phone and not valid_phone(customer_phone):
        errors.append("Customer phone looks invalid "
                      "(7-15 digits, optional leading +).")

    idempotency_key = (request.form.get("idempotency_key") or "").strip()
    if idempotency_key and not IDEMPOTENCY_RE.match(idempotency_key):
        errors.append("Invalid form token. Reload the New Bill page.")
        idempotency_key = ""
    if not idempotency_key:
        idempotency_key = uuid.uuid4().hex

    # Merge duplicate item lines (same item submitted twice = one line,
    # quantity taken once — the form has one qty field per item).
    wanted = {}   # item_id -> qty
    for raw_id in request.form.getlist("item_id"):
        try:
            iid = int(raw_id)
        except (TypeError, ValueError):
            errors.append("Invalid item in bill.")
            continue
        if iid in wanted:
            continue  # duplicate line merged
        raw_qty = (request.form.get(f"qty_{iid}") or "0").strip() or "0"
        try:
            qty = int(raw_qty)
        except ValueError:
            errors.append("Quantity must be a whole number.")
            continue
        if qty < 0 or qty > MAX_QTY:
            errors.append(f"Quantity must be between 0 and {MAX_QTY:,}.")
            continue
        if qty > 0:
            wanted[iid] = qty

    if errors:
        return fail(errors, "index")
    if not wanted:
        return fail(["Add at least one item with quantity above 0."], "index")

    now = now_ist()
    bill_date = now.strftime("%Y-%m-%d")
    created_at = now.strftime("%Y-%m-%d %H:%M:%S")

    # One immediate transaction: idempotency check + stock check + bill
    # number + bill + line items + stock decrement. Serializes writers.
    db.execute("BEGIN IMMEDIATE")
    try:
        existing = db.execute(
            "SELECT id FROM bills WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if existing:
            db.execute("ROLLBACK")
            flash("This bill was already created (double submit ignored).",
                  "success")
            return redirect(url_for("view_bill", bill_id=existing["id"]))

        lines = []
        oversells = []
        for iid, qty in wanted.items():
            item = db.execute(
                "SELECT * FROM items WHERE id = ?", (iid,)).fetchone()
            if item is None:
                db.execute("ROLLBACK")
                return fail(["An item in this bill no longer exists. "
                             "Reload the New Bill page."], "index")
            # Untracked items (stock NULL / services) never warn and
            # never deduct. Tracked oversell deducts only what exists.
            if item["stock"] is None:
                deducted = 0
            else:
                deducted = min(qty, item["stock"])
                if qty > item["stock"]:
                    oversells.append({
                        "item_id": item["id"], "name": item["name"],
                        "stock": item["stock"], "qty": qty,
                    })
            lines.append({
                "item_id": item["id"],
                "name": item["name"],
                "price": item["price"],
                "qty": qty,
                "amount": round(item["price"] * qty, 2),
                "stock_deducted": deducted,
            })

        if oversells:
            # Proceed only if this POST is the signed confirmation of a
            # warning for exactly this bill, and stock has not got worse
            # since that warning (a new/worse oversell re-warns).
            warned_raw = request.form.get("oversell_warned") or ""
            warned = _parse_warned(warned_raw)
            signature = request.form.get("oversell_signature") or ""
            expected = _oversell_signature(
                wanted, discount_pct, customer_name, customer_phone,
                idempotency_key, warned_raw)
            confirmed = (
                request.form.get("oversell_confirmed") == "1"
                and bool(signature)
                and hmac.compare_digest(signature, expected)
                and all(
                    o["item_id"] in warned
                    and warned[o["item_id"]][1] == o["qty"]
                    and warned[o["item_id"]][0] >= o["stock"]
                    for o in oversells)
            )
            if not confirmed:
                db.execute("ROLLBACK")
                return _render_oversell_confirm(
                    oversells, lines, wanted, discount_pct,
                    customer_name, customer_phone, idempotency_key)

        totals = compute_totals(lines, discount_pct)
        bill_no = _next_bill_no(db, now, bill_date)
        cur = db.execute(
            """INSERT INTO bills (bill_no, bill_date, created_at, subtotal,
                   discount_pct, discount_amt, taxable, cgst, sgst, gst_rate,
                   grand_total, customer_name, customer_phone,
                   idempotency_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (bill_no, bill_date, created_at, totals["subtotal"],
             discount_pct, totals["discount_amt"], totals["taxable"],
             totals["cgst"], totals["sgst"], GST_RATE,
             totals["grand_total"], customer_name, customer_phone,
             idempotency_key),
        )
        bill_id = cur.lastrowid
        db.executemany(
            "INSERT INTO bill_items (bill_id, item_id, name, price, qty, "
            "amount, stock_deducted) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(bill_id, l["item_id"], l["name"], l["price"], l["qty"],
              l["amount"], l["stock_deducted"]) for l in lines],
        )
        for l in lines:
            # Deduct only what was actually in stock: on a confirmed
            # oversell this clamps stock to 0, never negative.
            if l["stock_deducted"] > 0:
                db.execute(
                    "UPDATE items SET stock = stock - ? "
                    "WHERE id = ? AND stock IS NOT NULL",
                    (l["stock_deducted"], l["item_id"]),
                )
        db.execute("COMMIT")
    except Exception:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    return redirect(url_for("view_bill", bill_id=bill_id))


@app.route("/bills/oversell-cancel", methods=["POST"])
def oversell_cancel():
    """Cancel on the oversell warning: no bill, no stock change — back to
    the billing form with the entered quantities/customer/discount kept
    so the owner can fix the quantity instead of re-typing the bill."""
    qty_prefill = {}
    for raw_id in request.form.getlist("item_id"):
        try:
            iid = int(raw_id)
            qty = int((request.form.get(f"qty_{iid}") or "0").strip() or "0")
        except (TypeError, ValueError):
            continue
        if 0 <= qty <= MAX_QTY:
            qty_prefill[iid] = qty
    raw_discount = (request.form.get("discount_pct") or "0").strip() or "0"
    try:
        discount_pct = float(raw_discount)
        if not math.isfinite(discount_pct) or not 0 <= discount_pct <= 100:
            discount_pct = 0
    except ValueError:
        discount_pct = 0
    idempotency_key = (request.form.get("idempotency_key") or "").strip()
    if not IDEMPOTENCY_RE.match(idempotency_key):
        idempotency_key = uuid.uuid4().hex
    db = get_db()
    items = db.execute("SELECT * FROM items ORDER BY category, name").fetchall()
    flash("Bill not created — fix the quantity or proceed anyway.",
          "error")
    return render_template(
        "new_bill.html", items=items, gst_rate=GST_RATE,
        idempotency_key=idempotency_key,
        prefill={
            "qty": qty_prefill,
            "discount_pct": discount_pct,
            "customer_name": (request.form.get("customer_name") or "")[:MAX_NAME_LEN],
            "customer_phone": (request.form.get("customer_phone") or "")[:20],
            "idempotency_key": idempotency_key,
        },
    )


@app.route("/bills/<int:bill_id>")
def view_bill(bill_id):
    db = get_db()
    bill = db.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone()
    if bill is None:
        flash("Bill not found.", "error")
        return redirect(url_for("history"))
    lines = db.execute(
        "SELECT * FROM bill_items WHERE bill_id = ? ORDER BY id", (bill_id,)
    ).fetchall()
    return render_template("bill.html", bill=bill, lines=lines,
                           reprint=False)


@app.route("/bills/<int:bill_id>/reprint")
def reprint_bill(bill_id):
    """Reprint an existing bill (e.g. it was never printed and the
    customer came back). Safe GET, login-required by the guard: renders
    the exact same receipt — same bill number, items, GST breakup,
    business and customer details, CANCELLED stamp if voided — and
    auto-opens the print dialog. Creates nothing, changes no totals,
    touches no stock."""
    db = get_db()
    bill = db.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone()
    if bill is None:
        flash("Bill not found.", "error")
        return redirect(url_for("history"))
    lines = db.execute(
        "SELECT * FROM bill_items WHERE bill_id = ? ORDER BY id", (bill_id,)
    ).fetchall()
    return render_template("bill.html", bill=bill, lines=lines,
                           reprint=True)


@app.route("/bills/<int:bill_id>/void", methods=["POST"])
def void_bill(bill_id):
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        bill = db.execute(
            "SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone()
        if bill is None:
            db.execute("ROLLBACK")
            flash("Bill not found.", "error")
            return redirect(url_for("history"))
        if bill["cancelled"]:
            db.execute("ROLLBACK")
            flash(f"Bill {bill['bill_no']} is already cancelled — "
                  "stock was not restored again.", "error")
            return redirect(url_for("view_bill", bill_id=bill_id))
        lines = db.execute(
            "SELECT * FROM bill_items WHERE bill_id = ?", (bill_id,)
        ).fetchall()
        for l in lines:
            item_id = l["item_id"]
            if item_id is None:
                # Pre-migration line: restore only on an unambiguous
                # exact-name match.
                matches = db.execute(
                    "SELECT id FROM items WHERE name = ?", (l["name"],)
                ).fetchall()
                item_id = matches[0]["id"] if len(matches) == 1 else None
            # Restore only what was actually deducted at sale time:
            # stock 3, oversold qty 5 -> void restores 3 (back to 3),
            # not 5. Untracked lines deducted 0. Legacy rows (NULL,
            # from before oversell existed, when qty could never
            # exceed stock) restore the full qty as before.
            restore = (l["stock_deducted"]
                       if l["stock_deducted"] is not None else l["qty"])
            if item_id is not None and restore > 0:
                db.execute(
                    "UPDATE items SET stock = stock + ? "
                    "WHERE id = ? AND stock IS NOT NULL",
                    (restore, item_id),
                )
        db.execute(
            "UPDATE bills SET cancelled = 1, cancelled_at = ? WHERE id = ?",
            (now_ist().strftime("%Y-%m-%d %H:%M:%S"), bill_id),
        )
        db.execute("COMMIT")
    except Exception:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    flash(f"Bill {bill['bill_no']} cancelled. Stock restored; it no longer "
          "counts in sales or customer totals.", "success")
    return redirect(url_for("view_bill", bill_id=bill_id))


@app.route("/history")
def history():
    db = get_db()
    date_filter = request.args.get("date") or now_ist().strftime("%Y-%m-%d")
    bills = db.execute(
        "SELECT * FROM bills WHERE bill_date = ? ORDER BY id DESC",
        (date_filter,),
    ).fetchall()
    # Cancelled bills stay visible but never count in the day total.
    day_total = round(
        sum(b["grand_total"] for b in bills if not b["cancelled"]), 2)
    active_count = sum(1 for b in bills if not b["cancelled"])
    return render_template(
        "history.html", bills=bills, date_filter=date_filter,
        day_total=day_total, active_count=active_count,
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
    values, errors = validate_item_form(request.form)
    if errors:
        return fail(errors, "items_list")
    db = get_db()
    db.execute(
        "INSERT INTO items (name, category, price, stock) VALUES (?, ?, ?, ?)",
        (values["name"], values["category"], values["price"],
         values["stock"]),
    )
    flash(f"Item '{values['name']}' added.", "success")
    return redirect(url_for("items_list"))


@app.route("/items/<int:item_id>/edit")
def edit_item(item_id):
    db = get_db()
    items = db.execute("SELECT * FROM items ORDER BY category, name").fetchall()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        flash("Item not found.", "error")
        return redirect(url_for("items_list"))
    return render_template("items.html", items=items, edit_item=item)


@app.route("/items/<int:item_id>/update", methods=["POST"])
def update_item(item_id):
    values, errors = validate_item_form(request.form)
    if errors:
        return fail(errors, "edit_item", item_id=item_id)
    db = get_db()
    cur = db.execute(
        "UPDATE items SET name = ?, category = ?, price = ?, stock = ? "
        "WHERE id = ?",
        (values["name"], values["category"], values["price"],
         values["stock"], item_id),
    )
    if cur.rowcount == 0:
        flash("Item not found — nothing updated.", "error")
    else:
        flash(f"Item '{values['name']}' updated.", "success")
    return redirect(url_for("items_list"))


@app.route("/items/<int:item_id>/delete", methods=["POST"])
def delete_item(item_id):
    db = get_db()
    cur = db.execute("DELETE FROM items WHERE id = ?", (item_id,))
    if cur.rowcount == 0:
        flash("Item not found — nothing deleted.", "error")
    else:
        flash("Item deleted. Past bills keep their saved item names/prices.",
              "success")
    return redirect(url_for("items_list"))


# ---------------------------------------------------------------------------
# Routes — customers (cancelled bills excluded from totals)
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
        if not b["cancelled"]:
            entry["total_spent"] = round(
                entry["total_spent"] + b["grand_total"], 2)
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
    active = [b for b in bills if not b["cancelled"]]
    detail["total_spent"] = round(sum(b["grand_total"] for b in active), 2)
    detail["bill_count"] = len(active)
    return render_template(
        "customers.html", customers=None,
        detail=detail, detail_bills=detail_bills,
    )


# ---------------------------------------------------------------------------
# Routes — sales (cancelled bills excluded everywhere)
# ---------------------------------------------------------------------------
@app.route("/sales")
def sales():
    db = get_db()
    today = now_ist().date()
    today_str = today.strftime("%Y-%m-%d")
    active = "COALESCE(cancelled, 0) = 0"

    row = db.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(grand_total), 0) AS total "
        f"FROM bills WHERE bill_date = ? AND {active}",
        (today_str,),
    ).fetchone()
    today_stats = {"count": row["c"], "total": round(row["total"], 2)}

    row = db.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(grand_total), 0) AS total "
        f"FROM bills WHERE {active}"
    ).fetchone()
    overall_stats = {"count": row["c"], "total": round(row["total"], 2)}

    start = today - timedelta(days=6)
    rows = db.execute(
        "SELECT bill_date, COUNT(*) AS c, COALESCE(SUM(grand_total), 0) AS total "
        f"FROM bills WHERE bill_date >= ? AND {active} GROUP BY bill_date",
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
            "business_gstin": (request.form.get("business_gstin") or "").strip().upper(),
        }
        errors = []
        if len(values["business_name"]) > MAX_NAME_LEN:
            errors.append(
                f"Business name is too long (max {MAX_NAME_LEN} characters).")
        if len(values["business_address"]) > MAX_ADDRESS_LEN:
            errors.append(
                f"Address is too long (max {MAX_ADDRESS_LEN} characters).")
        if not valid_phone(values["business_phone"]):
            errors.append("Business phone looks invalid "
                          "(7-15 digits, optional leading +).")
        if not valid_gstin(values["business_gstin"]):
            errors.append("GSTIN format looks invalid "
                          "(15 characters, e.g. 19ABCDE1234F1Z5).")
        if errors:
            return fail(errors, "business")
        db.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            list(values.items()),
        )
        flash("Business profile saved.", "success")
        return redirect(url_for("business", saved=1))
    return render_template(
        "business.html", saved=request.args.get("saved") == "1"
    )


# ---------------------------------------------------------------------------
# Routes — backup download + CSV export (login required, like everything)
# ---------------------------------------------------------------------------
@app.route("/backup")
def backup():
    """One-click consistent SQLite backup via the SQLite backup API."""
    src = _connect()
    try:
        with tempfile.NamedTemporaryFile(
                suffix=".db", delete=False) as tmp:
            tmp_path = tmp.name
        dest = sqlite3.connect(tmp_path)
        try:
            src.backup(dest)
        finally:
            dest.close()
        data = Path(tmp_path).read_bytes()
        Path(tmp_path).unlink(missing_ok=True)
    finally:
        src.close()
    stamp = now_ist().strftime("%Y%m%d-%H%M%S")
    return Response(
        data,
        mimetype="application/x-sqlite3",
        headers={"Content-Disposition":
                 f'attachment; filename="billdesk-backup-{stamp}.db"'},
    )


@app.route("/export/bills.csv")
def export_bills_csv():
    db = get_db()
    bills = db.execute(
        "SELECT * FROM bills ORDER BY created_at, id").fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "bill_no", "bill_date", "created_at", "customer_name",
        "customer_phone", "subtotal", "discount_pct", "discount_amt",
        "taxable", "cgst", "sgst", "gst_rate", "grand_total", "cancelled",
    ])
    for b in bills:
        writer.writerow([
            b["bill_no"], b["bill_date"], b["created_at"],
            b["customer_name"] or "", b["customer_phone"] or "",
            f"{b['subtotal']:.2f}", b["discount_pct"],
            f"{b['discount_amt']:.2f}", f"{b['taxable']:.2f}",
            f"{b['cgst']:.2f}", f"{b['sgst']:.2f}", b["gst_rate"],
            f"{b['grand_total']:.2f}", int(b["cancelled"] or 0),
        ])
    stamp = now_ist().strftime("%Y%m%d")
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition":
                 f'attachment; filename="billdesk-bills-{stamp}.csv"'},
    )


# Schema is created/migrated ONCE here at startup — not per request.
init_db()

if __name__ == "__main__":
    host = os.environ.get("BILLDESK_HOST", "127.0.0.1")
    port = int(os.environ.get("BILLDESK_PORT", "5000"))
    print(f"BillDesk on http://{host}:{port}  (database: {db_path()})")
    if host == "0.0.0.0":
        print("WARNING: bound to all interfaces — reachable on your LAN "
              "over plain HTTP. Use only on a trusted network.")
    try:
        from waitress import serve
        serve(app, host=host, port=port)
    except ImportError:
        print("waitress not installed — falling back to Flask's server "
              "(debug OFF). Install requirements for production use.")
        app.run(host=host, port=port, debug=False)
