"""P0 production-readiness tests for BillDesk (Flask version).

Run:  python tests/test_p0.py     (needs flask + waitress installed)
Real execution via Flask test client; prints exact pass/fail counts and
exits non-zero on any failure. Uses throwaway temp databases only.
The password below is a test fixture for a temp DB, not a real credential.
"""
import os
import re
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="billdesk-test-"))
os.environ["BILLDESK_DB"] = str(TMP / "billing.db")
os.environ["BILLDESK_SECRET_KEY"] = "test-only-secret"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as billdesk  # noqa: E402

app = billdesk.app
app.config["TESTING"] = True
TEST_PW = "test-owner-password-1"

passed = failed = 0
failures = []


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {name}")
    else:
        failed += 1
        failures.append(name)
        print(f"  FAIL {name} {detail}")


def csrf(client):
    with client.session_transaction() as s:
        return s.get("csrf_token")


def db():
    conn = sqlite3.connect(os.environ["BILLDESK_DB"])
    conn.row_factory = sqlite3.Row
    return conn


def scalar(sql, args=()):
    conn = db()
    try:
        return conn.execute(sql, args).fetchone()[0]
    finally:
        conn.close()


def post(client, path, data, follow=True):
    data = dict(data)
    data.setdefault("csrf_token", csrf(client))
    return client.post(path, data=data, follow_redirects=follow)


c = app.test_client()

print("== first-run setup + login + CSRF ==")
r = c.get("/", follow_redirects=False)
check("fresh DB: / redirects to setup", r.status_code == 302 and "/setup" in r.headers["Location"])
r = c.get("/setup")
check("setup screen renders", r.status_code == 200 and b"First-time Setup" in r.data)
check("setup screen shows demo credentials",
      billdesk.DEMO_USERNAME.encode() in r.data
      and billdesk.DEMO_PASSWORD.encode() in r.data)

print("== demo login (fresh install, before owner setup) ==")
r = c.get("/login")
check("login page shows demo box with username + password",
      r.status_code == 200 and b"Demo login" in r.data
      and billdesk.DEMO_USERNAME.encode() in r.data
      and billdesk.DEMO_PASSWORD.encode() in r.data)
r = post(c, "/login", {"username": billdesk.DEMO_USERNAME,
                       "password": "wrong-demo-password"})
check("demo wrong password -> 401 visible error",
      r.status_code == 401 and b"Wrong password" in r.data)
r = post(c, "/login", {"username": billdesk.DEMO_USERNAME,
                       "password": billdesk.DEMO_PASSWORD})
check("demo login works on fresh install, New Bill loads",
      r.status_code == 200 and b"New Bill" in r.data)
check("demo session shows DEMO badge", b"DEMO" in r.data)
demo_stored = scalar("SELECT value FROM settings WHERE key='demo_password_hash'")
check("demo password stored hashed, not plaintext",
      demo_stored and billdesk.DEMO_PASSWORD not in demo_stored
      and demo_stored.startswith(("scrypt:", "pbkdf2:")))
r = post(c, "/logout", {})
check("demo logout -> login screen", b"Admin Login" in r.data)
c.get("/setup")  # re-seed CSRF token for the setup posts below

r = post(c, "/setup", {"password": "short", "confirm_password": "short"})
check("short password rejected visibly", r.status_code == 400 and b"at least 8" in r.data)
r = post(c, "/setup", {"password": TEST_PW, "confirm_password": "different-1"})
check("mismatched confirm rejected visibly", r.status_code == 400 and b"do not match" in r.data)
r = post(c, "/setup", {"password": TEST_PW, "confirm_password": TEST_PW})
check("owner sets password -> logged in, New Bill loads", r.status_code == 200 and b"New Bill" in r.data)
stored = scalar("SELECT value FROM settings WHERE key='admin_password_hash'")
check("password stored hashed, not plaintext", stored and TEST_PW not in stored and stored.startswith(("scrypt:", "pbkdf2:")))
r = c.get("/setup", follow_redirects=False)
check("setup unavailable after password set", r.status_code == 302 and "/login" in r.headers["Location"])

# CSRF: missing and wrong token on a mutating route
r = c.post("/items/add", data={"name": "X", "price": "10"})
check("POST without CSRF token -> 400", r.status_code == 400)
r = c.post("/items/add", data={"name": "X", "price": "10", "csrf_token": "wrong"})
check("POST with wrong CSRF token -> 400", r.status_code == 400)
check("CSRF-blocked item not saved", scalar("SELECT COUNT(*) FROM items") == 0)

r = post(c, "/logout", {})
check("logout -> login screen", b"Admin Login" in r.data)
r = c.get("/", follow_redirects=False)
check("logged out: / redirects to login", r.status_code == 302 and "/login" in r.headers["Location"])
r = c.get("/backup", follow_redirects=False)
check("logged out: backup blocked", r.status_code == 302 and "/login" in r.headers["Location"])
# need a csrf token in session for login attempts
c.get("/login")
r = post(c, "/login", {"password": "wrong-password"})
check("wrong password -> 401 visible error", r.status_code == 401 and b"Wrong password" in r.data)
r = post(c, "/login", {"password": TEST_PW})
check("correct password logs in", r.status_code == 200 and b"New Bill" in r.data)

print("== demo + owner login after personal account exists ==")
post(c, "/logout", {})
c.get("/login")
r = post(c, "/login", {"username": billdesk.DEMO_USERNAME,
                       "password": billdesk.DEMO_PASSWORD})
check("demo login still works after owner setup",
      r.status_code == 200 and b"New Bill" in r.data)
post(c, "/logout", {})
c.get("/login")
r = post(c, "/login", {"username": "owner", "password": TEST_PW})
check("owner username + owner password logs in",
      r.status_code == 200 and b"New Bill" in r.data)
post(c, "/logout", {})
c.get("/login")
r = post(c, "/login", {"username": "bob", "password": TEST_PW})
check("unknown username rejected even with owner password",
      r.status_code == 401 and b"Wrong password" in r.data)
r = post(c, "/login", {"username": billdesk.DEMO_USERNAME,
                       "password": TEST_PW})
check("demo username with owner password rejected",
      r.status_code == 401 and b"Wrong password" in r.data)
r = post(c, "/login", {"password": TEST_PW})
check("owner login again for remaining tests",
      r.status_code == 200 and b"New Bill" in r.data)

print("== item validation (visible errors, nothing saved) ==")
for label, data, needle in [
    ("negative price", {"name": "Bad", "price": "-50"}, b"greater than 0"),
    ("zero price", {"name": "Bad", "price": "0"}, b"greater than 0"),
    ("inf price", {"name": "Bad", "price": "inf"}, b"finite"),
    ("nan price", {"name": "Bad", "price": "nan"}, b"finite"),
    ("text price", {"name": "Bad", "price": "abc"}, b"must be a number"),
    ("empty name", {"name": "", "price": "10"}, b"name is required"),
    ("overlong name", {"name": "x" * 101, "price": "10"}, b"too long"),
    ("overlong category", {"name": "Ok", "category": "y" * 51, "price": "10"}, b"too long"),
    ("invalid stock", {"name": "Ok", "price": "10", "stock": "abc"}, b"Stock must be"),
    ("negative stock", {"name": "Ok", "price": "10", "stock": "-3"}, b"Stock must be between"),
]:
    r = post(c, "/items/add", data)
    check(f"add item rejected: {label}", needle in r.data, r.data[:200])
check("no invalid items saved", scalar("SELECT COUNT(*) FROM items") == 0)

post(c, "/items/add", {"name": "Masala Dosa", "category": "Food", "price": "100", "stock": "10"})
post(c, "/items/add", {"name": "Filter Coffee", "category": "Drinks", "price": "50", "stock": "2"})
post(c, "/items/add", {"name": "Bulk Thali", "category": "Food", "price": "200", "stock": "1000"})
check("3 valid items saved", scalar("SELECT COUNT(*) FROM items") == 3)
dosa = scalar("SELECT id FROM items WHERE name='Masala Dosa'")
coffee = scalar("SELECT id FROM items WHERE name='Filter Coffee'")
thali = scalar("SELECT id FROM items WHERE name='Bulk Thali'")

r = post(c, f"/items/{dosa}/update", {"name": "Masala Dosa", "price": "-1", "stock": "10"})
check("update with negative price rejected visibly", b"greater than 0" in r.data)
check("price unchanged after bad update", scalar("SELECT price FROM items WHERE id=?", (dosa,)) == 100)

print("== business profile validation ==")
r = post(c, "/business", {"business_name": "Cafe Test", "business_phone": "abc", "business_gstin": ""})
check("invalid business phone rejected", b"phone looks invalid" in r.data)
r = post(c, "/business", {"business_name": "Cafe Test", "business_phone": "9876543210", "business_gstin": "BADGSTIN"})
check("invalid GSTIN rejected", b"GSTIN format" in r.data)
r = post(c, "/business", {"business_name": "Cafe Test", "business_address": "MG Road",
                          "business_phone": "+91 98765-43210", "business_gstin": "19abcde1234f1z5"})
check("valid profile saved (GSTIN normalised)", b"saved" in r.data.lower()
      and scalar("SELECT value FROM settings WHERE key='business_gstin'") == "19ABCDE1234F1Z5")

print("== bill validation ==")
def bill_data(**kw):
    base = {"item_id": [str(dosa)], f"qty_{dosa}": "1", "discount_pct": "0",
            "idempotency_key": os.urandom(8).hex()}
    base.update(kw)
    return base

for label, data, needle in [
    ("discount >100", bill_data(discount_pct="101"), b"Discount % must be between"),
    ("discount negative", bill_data(discount_pct="-5"), b"Discount % must be between"),
    ("discount nan", bill_data(discount_pct="nan"), b"finite"),
    ("discount inf", bill_data(discount_pct="inf"), b"finite"),
    ("qty too large", bill_data(**{f"qty_{dosa}": "10000"}), b"Quantity must be between"),
    ("qty negative", bill_data(**{f"qty_{dosa}": "-2"}), b"Quantity must be between"),
    ("qty text", bill_data(**{f"qty_{dosa}": "abc"}), b"whole number"),
    ("empty bill", bill_data(**{f"qty_{dosa}": "0"}), b"at least one item"),
    ("bad customer phone", bill_data(customer_phone="call-me"), b"phone looks invalid"),
    ("overlong customer name", bill_data(customer_name="z" * 101), b"too long"),
]:
    r = post(c, "/bills/create", data)
    check(f"bill rejected: {label}", needle in r.data, r.data[:200])
check("no invalid bills saved", scalar("SELECT COUNT(*) FROM bills") == 0)
check("stock untouched by invalid bills", scalar("SELECT stock FROM items WHERE id=?", (dosa,)) == 10)

print("== oversell warning (not hard block, not silent) ==")
r = post(c, "/bills/create", {"item_id": [str(coffee)], f"qty_{coffee}": "10",
                              "discount_pct": "0", "idempotency_key": "oversell-key-1"})
check("oversell shows warning naming item, stock vs entered",
      b"Not enough stock" in r.data and b"Filter Coffee" in r.data
      and b"only 2 in stock, you entered 10" in r.data
      and b"Do you still want to proceed?" in r.data
      and b"Proceed anyway" in r.data)
check("oversell warning: no bill created, stock intact",
      scalar("SELECT COUNT(*) FROM bills") == 0
      and scalar("SELECT stock FROM items WHERE id=?", (coffee,)) == 2)
r = post(c, "/bills/oversell-cancel",
         {"item_id": [str(coffee)], f"qty_{coffee}": "10",
          "discount_pct": "0", "idempotency_key": "oversell-key-1"})
check("oversell cancel: back to billing, qty preserved, no bill",
      b"New Bill" in r.data and b'name="qty_%d"' % coffee in r.data
      and b'value="10"' in r.data
      and scalar("SELECT COUNT(*) FROM bills") == 0
      and scalar("SELECT stock FROM items WHERE id=?", (coffee,)) == 2)

print("== GST math + duplicate-line merge + double-submit ==")
# 2x100 + 1x50 = 250, discount 10% -> taxable 225, GST 11.25, grand 236.25
data = {"item_id": [str(dosa), str(dosa), str(coffee)],
        f"qty_{dosa}": "2", f"qty_{coffee}": "1",
        "discount_pct": "10", "customer_name": "Asha", "customer_phone": "9876543210",
        "idempotency_key": "gst-bill-key-1"}
r = post(c, "/bills/create", data, follow=False)
check("bill created (redirect to receipt)", r.status_code == 302 and "/bills/" in r.headers["Location"])
bill1 = int(r.headers["Location"].rstrip("/").split("/")[-1])
conn = db(); b = conn.execute("SELECT * FROM bills WHERE id=?", (bill1,)).fetchone()
lines = conn.execute("SELECT * FROM bill_items WHERE bill_id=?", (bill1,)).fetchall(); conn.close()
check("duplicate lines merged (2 lines, dosa qty 2)",
      len(lines) == 2 and [l["qty"] for l in lines if l["name"] == "Masala Dosa"] == [2])
check("GST reconcile: subtotal/discount/taxable",
      (b["subtotal"], b["discount_amt"], b["taxable"]) == (250, 25, 225), dict(b))
check("GST reconcile: cgst+sgst=11.25, grand=236.25",
      round(b["cgst"] + b["sgst"], 2) == 11.25 and b["grand_total"] == 236.25
      and round(b["taxable"] + b["cgst"] + b["sgst"], 2) == b["grand_total"])
check("stock decremented once per merged line",
      scalar("SELECT stock FROM items WHERE id=?", (dosa,)) == 8
      and scalar("SELECT stock FROM items WHERE id=?", (coffee,)) == 1)
r2 = post(c, "/bills/create", data, follow=False)
check("double-submit -> same bill, no duplicate",
      r2.status_code == 302 and r2.headers["Location"] == r.headers["Location"]
      and scalar("SELECT COUNT(*) FROM bills") == 1
      and scalar("SELECT stock FROM items WHERE id=?", (dosa,)) == 8)
r = c.get(f"/bills/{bill1}")
check("receipt shows business + GSTIN + total",
      b"Cafe Test" in r.data and b"19ABCDE1234F1Z5" in r.data and b"236.25" in r.data)

print("== concurrency: 20 simultaneous bills, unique numbers ==")
results, errors = [], []
def worker(n):
    try:
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["logged_in"] = True
            s["csrf_token"] = f"tok-{n}"
        resp = cl.post("/bills/create", data={
            "csrf_token": f"tok-{n}", "item_id": [str(thali)],
            f"qty_{thali}": "1", "discount_pct": "0",
            "idempotency_key": f"conc-key-{n}"}, follow_redirects=False)
        results.append(resp.status_code)
    except Exception as e:  # noqa: BLE001
        errors.append(repr(e))
threads = [threading.Thread(target=worker, args=(n,)) for n in range(20)]
[t.start() for t in threads]; [t.join() for t in threads]
check("20 concurrent creates all succeed", results == [302] * 20 and not errors, f"{results} {errors}")
check("21 bills total, all bill_no unique",
      scalar("SELECT COUNT(*) FROM bills") == 21
      and scalar("SELECT COUNT(DISTINCT bill_no) FROM bills") == 21)
check("stock decremented exactly 20", scalar("SELECT stock FROM items WHERE id=?", (thali,)) == 980)
try:
    conn = db(); conn.execute(
        "INSERT INTO bills (bill_no,bill_date,created_at,subtotal,taxable,cgst,sgst,gst_rate,grand_total)"
        " VALUES (?, '2026-01-01','2026-01-01 00:00:00',1,1,0,0,5,1)",
        (scalar("SELECT bill_no FROM bills LIMIT 1"),)); conn.commit(); dup_ok = True
except sqlite3.IntegrityError:
    dup_ok = False
finally:
    conn.rollback(); conn.close()
check("UNIQUE constraint rejects duplicate bill_no at DB level", not dup_ok)

print("== void / cancel ==")
total_before = scalar("SELECT COALESCE(SUM(grand_total),0) FROM bills WHERE cancelled=0")
r = post(c, f"/bills/{bill1}/void", {})
check("void shows cancelled receipt", b"CANCELLED" in r.data)
check("stock restored on void",
      scalar("SELECT stock FROM items WHERE id=?", (dosa,)) == 10
      and scalar("SELECT stock FROM items WHERE id=?", (coffee,)) == 2)
r = post(c, f"/bills/{bill1}/void", {})
check("double-void safe (visible msg, stock not restored twice)",
      b"already cancelled" in r.data
      and scalar("SELECT stock FROM items WHERE id=?", (dosa,)) == 10)
today_total = scalar("SELECT COALESCE(SUM(grand_total),0) FROM bills WHERE cancelled=0")
r = c.get("/sales")
check("sales total excludes cancelled bill",
      round(total_before - today_total, 2) == 236.25
      and f"{today_total:.2f}".encode() in r.data
      and b"Cancelled bills are excluded" in r.data)
r = c.get("/customers")
check("customer total excludes cancelled (Asha 0.00 / 0 bills)",
      b"Asha" in r.data and b"0.00" in r.data)
r = c.get("/customers/detail?phone=9876543210")
check("customer detail marks cancelled + excludes from total",
      b"Cancelled" in r.data and b"Total spent: \xe2\x82\xb90.00" in r.data)
r = c.get("/history")
check("history shows Cancelled badge", b"badge-cancelled" in r.data and b"Cancelled" in r.data)

print("== backup + CSV ==")
r = c.get("/backup")
check("backup downloads as .db attachment",
      r.status_code == 200 and "attachment" in r.headers.get("Content-Disposition", "")
      and r.data[:15] == b"SQLite format 3")
bak = TMP / "restored.db"; bak.write_bytes(r.data)
conn = sqlite3.connect(bak)
check("backup is a valid DB with all bills",
      conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 21
      and conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
conn.close()
r = c.get("/export/bills.csv")
text = r.data.decode()
check("CSV export: header + 21 rows + cancelled flag",
      r.status_code == 200 and text.startswith("bill_no,bill_date,")
      and len(text.strip().splitlines()) == 22
      and re.search(r",1\s*$", text, re.M) is not None)

print("== schema: WAL + indexes ==")
conn = db()
check("WAL mode on", conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal")
idx = {row[1] for row in conn.execute("PRAGMA index_list(bills)")}
idx_items = {row[1] for row in conn.execute("PRAGMA index_list(bill_items)")}
conn.close()
check("indexes exist (bill_date, phone, name, bill_items.bill_id)",
      {"idx_bills_bill_date", "idx_bills_customer_phone",
       "idx_bills_customer_name"} <= idx and "idx_bill_items_bill_id" in idx_items,
      f"{idx} {idx_items}")

print("== oversell confirm override ==")
post(c, "/items/add", {"name": "Coke", "category": "Drinks", "price": "40", "stock": "3"})
post(c, "/items/add", {"name": "Home Delivery", "category": "Service", "price": "100", "stock": ""})
coke = scalar("SELECT id FROM items WHERE name='Coke'")
service = scalar("SELECT id FROM items WHERE name='Home Delivery'")
bills_before = scalar("SELECT COUNT(*) FROM bills")

def hidden(data, name):
    m = re.search(rb'name="%s" value="([^"]*)"' % name.encode(), data)
    return m.group(1).decode() if m else None

def oversell_attempt(key, qty=5, **extra):
    data = {"item_id": [str(coke)], f"qty_{coke}": str(qty),
            "discount_pct": "0", "customer_name": "Ravi",
            "customer_phone": "9812345678", "idempotency_key": key}
    data.update(extra)
    return post(c, "/bills/create", data, follow=False), data

r, attempt = oversell_attempt("coke-oversell-1")
check("Coke stock 3, qty 5 -> warning, no bill, stock still 3",
      r.status_code == 200 and b"only 3 in stock, you entered 5" in r.data
      and scalar("SELECT COUNT(*) FROM bills") == bills_before
      and scalar("SELECT stock FROM items WHERE id=?", (coke,)) == 3)
confirm = dict(attempt, oversell_confirmed="1",
               oversell_warned=hidden(r.data, "oversell_warned"),
               oversell_signature=hidden(r.data, "oversell_signature"))
r = post(c, "/bills/create", confirm, follow=False)
coke_bill = int(r.headers["Location"].rstrip("/").split("/")[-1]) \
    if r.status_code == 302 else None
check("Proceed anyway -> bill created with qty 5, stock clamped to 0",
      r.status_code == 302 and coke_bill is not None
      and scalar("SELECT qty FROM bill_items WHERE bill_id=?", (coke_bill,)) == 5
      and scalar("SELECT stock FROM items WHERE id=?", (coke,)) == 0
      and scalar("SELECT grand_total FROM bills WHERE id=?", (coke_bill,)) == 210.0)
check("stock_deducted records actual deduction (3, not 5)",
      scalar("SELECT stock_deducted FROM bill_items WHERE bill_id=?",
             (coke_bill,)) == 3)
r2 = post(c, "/bills/create", confirm, follow=False)
check("double-confirm -> same bill (idempotency), stock still 0",
      r2.status_code == 302 and r2.headers["Location"] == r.headers["Location"]
      and scalar("SELECT COUNT(*) FROM bills") == bills_before + 1
      and scalar("SELECT stock FROM items WHERE id=?", (coke,)) == 0)
r = post(c, f"/bills/{coke_bill}/void", {})
check("void oversold bill restores actual deducted (0 -> 3, not 5)",
      b"CANCELLED" in r.data
      and scalar("SELECT stock FROM items WHERE id=?", (coke,)) == 3)

# Tampering after the warning must not bypass a fresh warning.
r, attempt = oversell_attempt("coke-oversell-2")
tampered = dict(attempt, oversell_confirmed="1",
                oversell_warned=hidden(r.data, "oversell_warned"),
                oversell_signature=hidden(r.data, "oversell_signature"))
tampered[f"qty_{coke}"] = "9"   # qty changed after seeing the warning
r = post(c, "/bills/create", tampered, follow=False)
check("tampered confirm (qty 5 -> 9) re-warns, no bill, stock 3",
      r.status_code == 200 and b"only 3 in stock, you entered 9" in r.data
      and scalar("SELECT COUNT(*) FROM bills") == bills_before + 1
      and scalar("SELECT stock FROM items WHERE id=?", (coke,)) == 3)
# A bare confirm flag with no valid signature also re-warns.
r = post(c, "/bills/create",
         dict(attempt, oversell_confirmed="1",
              idempotency_key="coke-oversell-3"), follow=False)
check("confirm flag without signature re-warns, no bill",
      r.status_code == 200 and b"Not enough stock" in r.data
      and scalar("SELECT COUNT(*) FROM bills") == bills_before + 1)

# Confirm flag must not bypass other validation / CSRF / login.
r, attempt = oversell_attempt("coke-oversell-4")
sig = {"oversell_confirmed": "1",
       "oversell_warned": hidden(r.data, "oversell_warned"),
       "oversell_signature": hidden(r.data, "oversell_signature")}
r = post(c, "/bills/create", dict(attempt, discount_pct="101", **sig))
check("confirm + discount 101 still rejected, no bill",
      b"Discount % must be between" in r.data
      and scalar("SELECT COUNT(*) FROM bills") == bills_before + 1)
r = post(c, "/bills/create",
         dict(attempt, **{f"qty_{coke}": "10000"}, **sig))
check("confirm + qty over cap still rejected, no bill",
      b"Quantity must be between" in r.data
      and scalar("SELECT COUNT(*) FROM bills") == bills_before + 1)
r = c.post("/bills/create", data=dict(attempt, **sig))  # no CSRF token
check("confirm without CSRF -> 400, no bill",
      r.status_code == 400
      and scalar("SELECT COUNT(*) FROM bills") == bills_before + 1
      and scalar("SELECT stock FROM items WHERE id=?", (coke,)) == 3)
anon = app.test_client()
anon.get("/login")
r = post(anon, "/bills/create", dict(attempt, **sig), follow=False)
check("confirm while logged out -> login redirect, no bill",
      r.status_code == 302 and "/login" in r.headers["Location"]
      and scalar("SELECT COUNT(*) FROM bills") == bills_before + 1)

# Untracked item never warns, however large the qty.
r = post(c, "/bills/create",
         {"item_id": [str(service)], f"qty_{service}": "50",
          "discount_pct": "0", "idempotency_key": "service-bill-1"},
         follow=False)
service_bill = int(r.headers["Location"].rstrip("/").split("/")[-1]) \
    if r.status_code == 302 else None
check("untracked service qty 50 -> bill directly, no warning",
      r.status_code == 302 and service_bill is not None
      and scalar("SELECT stock FROM items WHERE id=?", (service,)) is None)
post(c, f"/bills/{service_bill}/void", {})
check("void untracked bill leaves stock untracked (NULL)",
      scalar("SELECT stock FROM items WHERE id=?", (service,)) is None)

# Mixed bill: only the oversold tracked item is named in the warning.
r = post(c, "/bills/create",
         {"item_id": [str(coke), str(dosa)], f"qty_{coke}": "5",
          f"qty_{dosa}": "1", "discount_pct": "0",
          "idempotency_key": "mixed-oversell-1"}, follow=False)
check("mixed bill warning names Coke only, no bill",
      r.status_code == 200 and b"only 3 in stock, you entered 5" in r.data
      and b"Masala Dosa" not in r.data
      and scalar("SELECT stock FROM items WHERE id=?", (dosa,)) == 10)
r = post(c, "/bills/oversell-cancel",
         {"item_id": [str(coke), str(dosa)], f"qty_{coke}": "5",
          f"qty_{dosa}": "1", "discount_pct": "0",
          "idempotency_key": "mixed-oversell-1"})
check("mixed cancel preserves both quantities",
      b'value="5"' in r.data and b'value="1"' in r.data
      and scalar("SELECT stock FROM items WHERE id=?", (coke,)) == 3)

# One active oversold bill to reprint (stock 3 -> 0 again).
r, attempt = oversell_attempt("coke-oversell-5")
confirm = dict(attempt, oversell_confirmed="1",
               oversell_warned=hidden(r.data, "oversell_warned"),
               oversell_signature=hidden(r.data, "oversell_signature"))
r = post(c, "/bills/create", confirm, follow=False)
reprint_bill_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
reprint_no = scalar("SELECT bill_no FROM bills WHERE id=?", (reprint_bill_id,))
check("second confirmed oversell bill active, stock 0",
      scalar("SELECT stock FROM items WHERE id=?", (coke,)) == 0)

print("== reprint from history ==")
r = c.get("/history")
check("history has Print button for the bill",
      b"/bills/%d/reprint" % reprint_bill_id in r.data and b">Print<" in r.data)
r = c.get("/customers/detail?phone=9812345678")
check("customer purchase history has Print button",
      b"/bills/%d/reprint" % reprint_bill_id in r.data and b">Print<" in r.data)
snap = (scalar("SELECT COUNT(*) FROM bills"),
        scalar("SELECT COALESCE(SUM(grand_total),0) FROM bills WHERE cancelled=0"),
        scalar("SELECT stock FROM items WHERE id=?", (coke,)))
r = c.get(f"/bills/{reprint_bill_id}/reprint")
check("reprint: same bill no/total/business/customer/GST + auto-print",
      r.status_code == 200 and reprint_no.encode() in r.data
      and b"Cafe Test" in r.data and b"210.00" in r.data
      and b"Ravi" in r.data and b"9812345678" in r.data
      and b"CGST" in r.data and b"Coke" in r.data
      and b"window.print()" in r.data and b"CANCELLED" not in r.data)
c.get(f"/bills/{reprint_bill_id}/reprint")
check("reprint is read-only (bills, sales total, stock unchanged)",
      snap == (scalar("SELECT COUNT(*) FROM bills"),
               scalar("SELECT COALESCE(SUM(grand_total),0) FROM bills WHERE cancelled=0"),
               scalar("SELECT stock FROM items WHERE id=?", (coke,))))
r = anon.get(f"/bills/{reprint_bill_id}/reprint", follow_redirects=False)
check("reprint requires login",
      r.status_code == 302 and "/login" in r.headers["Location"])
r = c.get("/bills/999999/reprint", follow_redirects=True)
check("reprint of missing bill -> visible not-found, no crash",
      b"Bill not found" in r.data)
post(c, f"/bills/{reprint_bill_id}/void", {})
r = c.get(f"/bills/{reprint_bill_id}/reprint")
check("cancelled bill reprint shows CANCELLED stamp, same number",
      b"CANCELLED" in r.data and reprint_no.encode() in r.data
      and scalar("SELECT stock FROM items WHERE id=?", (coke,)) == 3)

print("== old-schema DB migration ==")
old = TMP / "old-billing.db"
conn = sqlite3.connect(old)
conn.executescript("""
CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
  category TEXT NOT NULL DEFAULT 'General', price REAL NOT NULL);
CREATE TABLE bills (id INTEGER PRIMARY KEY AUTOINCREMENT, bill_no TEXT NOT NULL,
  bill_date TEXT NOT NULL, created_at TEXT NOT NULL, subtotal REAL NOT NULL,
  discount_pct REAL NOT NULL DEFAULT 0, discount_amt REAL NOT NULL DEFAULT 0,
  taxable REAL NOT NULL, cgst REAL NOT NULL, sgst REAL NOT NULL,
  gst_rate REAL NOT NULL, grand_total REAL NOT NULL);
CREATE TABLE bill_items (id INTEGER PRIMARY KEY AUTOINCREMENT,
  bill_id INTEGER NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
  name TEXT NOT NULL, price REAL NOT NULL, qty INTEGER NOT NULL, amount REAL NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
INSERT INTO items (name, category, price) VALUES ('Old Item', 'General', 80);
INSERT INTO bills (bill_no,bill_date,created_at,subtotal,taxable,cgst,sgst,gst_rate,grand_total)
  VALUES ('20260101-001','2026-01-01','2026-01-01 10:00:00',80,80,2,2,5,84);
INSERT INTO bills (bill_no,bill_date,created_at,subtotal,taxable,cgst,sgst,gst_rate,grand_total)
  VALUES ('20260101-001','2026-01-01','2026-01-01 10:05:00',80,80,2,2,5,84);
INSERT INTO bill_items (bill_id,name,price,qty,amount) VALUES (1,'Old Item',80,1,80);
""")
conn.commit(); conn.close()
os.environ["BILLDESK_DB"] = str(old)   # simulate restart on the old DB
billdesk.init_db()                     # what startup does, once
check("old bill intact after migration",
      scalar("SELECT grand_total FROM bills WHERE id=1") == 84
      and scalar("SELECT COUNT(*) FROM bill_items WHERE bill_id=1") == 1)
check("legacy duplicate bill_no de-duplicated, none lost",
      scalar("SELECT COUNT(*) FROM bills") == 2
      and scalar("SELECT COUNT(DISTINCT bill_no) FROM bills") == 2)
check("new columns default sane (cancelled=0)",
      scalar("SELECT COUNT(*) FROM bills WHERE cancelled=0") == 2)
# owner of migrated DB must set password (none existed), then billing works
c2 = app.test_client()
r = c2.get("/", follow_redirects=False)
check("migrated DB without password -> setup screen",
      r.status_code == 302 and "/setup" in r.headers["Location"])
c2.get("/setup")
r = post(c2, "/setup", {"password": TEST_PW, "confirm_password": TEST_PW})
check("setup on migrated DB works", b"New Bill" in r.data and b"Old Item" in r.data)
old_item = scalar("SELECT id FROM items WHERE name='Old Item'")
r = post(c2, "/bills/create", {"item_id": [str(old_item)], f"qty_{old_item}": "1",
                               "discount_pct": "0", "idempotency_key": "migrated-bill-1"},
         follow=False)
check("new bill works on migrated DB", r.status_code == 302
      and scalar("SELECT COUNT(*) FROM bills") == 3)
r = c2.get("/history?date=2026-01-01")
check("old bills visible in history", b"20260101-001" in r.data)
check("stock_deducted column auto-added, legacy rows NULL",
      scalar("SELECT stock_deducted FROM bill_items WHERE bill_id=1") is None)
r = c2.get("/bills/1/reprint")
check("reprint works on migrated legacy bill",
      r.status_code == 200 and b"20260101-001" in r.data and b"84.00" in r.data)
r = post(c2, "/bills/1/void", {})
check("void legacy bill (NULL stock_deducted) safe, stock stays untracked",
      b"CANCELLED" in r.data
      and scalar("SELECT stock FROM items WHERE id=?", (old_item,)) is None)

print(f"\n{passed} passed, {failed} failed")
if failures:
    print("FAILURES:", failures)
sys.exit(1 if failed else 0)
