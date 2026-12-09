import json
import os
import sqlite3
import urllib.request

LOCAL_DB = os.getenv("LOCAL_DB", "/data/data/com.termux/files/home/ledger.db")
RENDER_URL = os.getenv("RENDER_URL", "").rstrip("/")
IMPORT_TOKEN = os.getenv("LEDGER_IMPORT_TOKEN", "")

if not RENDER_URL or "<your-render-url>" in RENDER_URL:
    raise SystemExit("Set your real RENDER_URL first, e.g.: export RENDER_URL=https://melammu-ledger-treasury-bridge.onrender.com")

conn = sqlite3.connect(LOCAL_DB, timeout=10.0)
conn.row_factory = sqlite3.Row
cur = conn.cursor()

assets = []
try:
    cur.execute("SELECT name, amount FROM assets;")
    assets = [{"name": r["name"], "amount": r["amount"]} for r in cur.fetchall()]
except sqlite3.OperationalError:
    pass

holdings = []
try:
    cur.execute("SELECT routing_number, account_number, available_balance, last_sync_timestamp FROM account_holdings;")
    holdings = [dict(r) for r in cur.fetchall()]
except sqlite3.OperationalError:
    pass

conn.close()

payload = json.dumps({"assets": assets, "account_holdings": holdings}).encode("utf-8")
headers = {"Content-Type": "application/json"}
if IMPORT_TOKEN:
    headers["X-Ledger-Token"] = IMPORT_TOKEN

req = urllib.request.Request(f"{RENDER_URL}/ledger/import", data=payload, headers=headers, method="POST")
with urllib.request.urlopen(req, timeout=20) as resp:
    print("HTTP:", resp.status)
    print(resp.read().decode("utf-8"))
