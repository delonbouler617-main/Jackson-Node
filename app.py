import os
import sqlite3
from datetime import datetime, timezone
from flask import Flask, jsonify, request
import stripe

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

DB_PATH = os.getenv("DB_PATH", "/data/data/com.termux/files/home/ledger.db")
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_CONNECTED_ACCOUNT = os.getenv("STRIPE_CONNECTED_ACCOUNT", "acct_1UXn5aDUOWuMEPtM")
STRIPE_FINANCIAL_ACCOUNT_ID = os.getenv("STRIPE_FINANCIAL_ACCOUNT_ID", "")
LEDGER_IMPORT_TOKEN = os.getenv("LEDGER_IMPORT_TOKEN", "")

stripe.api_key = STRIPE_SECRET_KEY

app = Flask(__name__)


def get_db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db() -> None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "CREATE TABLE IF NOT EXISTS assets ("
        "name TEXT PRIMARY KEY, "
        "amount REAL NOT NULL);"
    )
    cur.execute(
        "CREATE TABLE IF NOT EXISTS account_holdings ("
        "routing_number TEXT NOT NULL, "
        "account_number TEXT NOT NULL, "
        "available_balance REAL NOT NULL, "
        "last_sync_timestamp TEXT NOT NULL, "
        "PRIMARY KEY (routing_number, account_number));"
    )
    cur.execute(
        "CREATE TABLE IF NOT EXISTS treasury_reconciliation_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "financial_account_id TEXT NOT NULL, "
        "local_ledger_usd REAL NOT NULL, "
        "sovereign_index_b1 REAL NOT NULL, "
        "stripe_cash_usd REAL NOT NULL, "
        "stripe_inbound_pending_usd REAL NOT NULL, "
        "delta_usd REAL NOT NULL, "
        "synced_at TEXT NOT NULL);"
    )
    conn.commit()
    conn.close()


def compute_ledger_equations(conn: sqlite3.Connection) -> dict:
    cur = conn.cursor()
    cur.execute("SELECT name, amount FROM assets;")
    assets_map = {row["name"]: float(row["amount"]) for row in cur.fetchall()}

    vcet_units = assets_map.get("vcet", 1500.0)
    hac_units = assets_map.get("hac", 25.5)
    mac_units = assets_map.get("mac", 3420.0)

    vcet_val = round(vcet_units * 0.001, 2)
    hac_val = round(hac_units * 1.0, 2)
    mac_val = round(mac_units * 0.005, 2)

    cell_a1_liquid_pool = round(vcet_val + mac_val + 0.93, 2)
    cell_a2_hard_asset_core = round(hac_val, 2)
    cell_b1_total_sovereign_index = round(cell_a1_liquid_pool + cell_a2_hard_asset_core, 2)

    cur.execute("SELECT routing_number, account_number, available_balance, last_sync_timestamp FROM account_holdings;")
    holdings = [dict(row) for row in cur.fetchall()]
    total_holdings_usd = round(sum(h["available_balance"] for h in holdings), 2)

    return {
        "assets": {
            "fiat_usd": assets_map.get("fiat_usd", 0.0),
            "vector_coin": assets_map.get("vector_coin", 0.0),
            "VCET": {"units": vcet_units, "multiplier": 0.001, "usd_value": vcet_val},
            "HAC": {"units": hac_units, "multiplier": 1.0, "usd_value": hac_val},
            "MAC": {"units": mac_units, "multiplier": 0.005, "usd_value": mac_val},
        },
        "equations": {
            "A1_LIQUID_POOL": cell_a1_liquid_pool,
            "A2_HARD_ASSET_CORE": cell_a2_hard_asset_core,
            "B1_TOTAL_SOVEREIGN_INDEX": cell_b1_total_sovereign_index,
        },
        "account_holdings": holdings,
        "total_holdings_usd": total_holdings_usd,
    }


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ONLINE_NO_KILL", "db_path": DB_PATH}), 200


@app.route("/ledger/equations", methods=["GET"])
def ledger_equations():
    conn = get_db()
    try:
        snapshot = compute_ledger_equations(conn)
        return jsonify(snapshot), 200
    finally:
        conn.close()


@app.route("/ledger/import", methods=["POST"])
def ledger_import():
    if LEDGER_IMPORT_TOKEN:
        provided = request.headers.get("X-Ledger-Token", "")
        if provided != LEDGER_IMPORT_TOKEN:
            return jsonify({"status": "UNAUTHORIZED"}), 401

    payload = request.get_json(silent=True) or {}
    assets_list = payload.get("assets", [])
    holdings_list = payload.get("account_holdings", [])

    conn = get_db()
    try:
        cur = conn.cursor()
        for item in assets_list:
            if "name" in item and "amount" in item:
                cur.execute(
                    "INSERT INTO assets (name, amount) VALUES (?, ?) "
                    "ON CONFLICT(name) DO UPDATE SET amount = excluded.amount;",
                    (str(item["name"]), float(item["amount"])),
                )
        for h in holdings_list:
            if {"routing_number", "account_number", "available_balance"}.issubset(h.keys()):
                ts = str(h.get("last_sync_timestamp") or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
                cur.execute(
                    "INSERT INTO account_holdings (routing_number, account_number, available_balance, last_sync_timestamp) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(routing_number, account_number) DO UPDATE SET "
                    "available_balance = excluded.available_balance, "
                    "last_sync_timestamp = excluded.last_sync_timestamp;",
                    (str(h["routing_number"]), str(h["account_number"]), float(h["available_balance"]), ts),
                )
        conn.commit()
        snapshot = compute_ledger_equations(conn)
        return jsonify({"status": "IMPORTED", "snapshot": snapshot}), 200
    finally:
        conn.close()


@app.route("/treasury/sync", methods=["POST", "GET"])
def treasury_sync():
    if not STRIPE_SECRET_KEY or not STRIPE_FINANCIAL_ACCOUNT_ID:
        return jsonify({
            "status": "CONFIG_REQUIRED",
            "message": "Set STRIPE_SECRET_KEY and STRIPE_FINANCIAL_ACCOUNT_ID (fa_...) in Render Environment Variables."
        }), 400

    conn = get_db()
    try:
        snapshot = compute_ledger_equations(conn)
        fa = stripe.treasury.FinancialAccount.retrieve(
            STRIPE_FINANCIAL_ACCOUNT_ID,
            stripe_account=STRIPE_CONNECTED_ACCOUNT if STRIPE_CONNECTED_ACCOUNT else None,
        )

        cash_cents = fa.get("balance", {}).get("cash", {}).get("usd", 0)
        inbound_cents = fa.get("balance", {}).get("inbound_pending", {}).get("usd", 0)
        outbound_cents = fa.get("balance", {}).get("outbound_pending", {}).get("usd", 0)

        stripe_cash_usd = round(cash_cents / 100.0, 2)
        stripe_inbound_usd = round(inbound_cents / 100.0, 2)
        stripe_outbound_usd = round(outbound_cents / 100.0, 2)

        local_total = snapshot["total_holdings_usd"]
        delta_usd = round(local_total - stripe_cash_usd, 2)
        synced_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        cur = conn.cursor()
        cur.execute(
            "INSERT INTO treasury_reconciliation_log "
            "(financial_account_id, local_ledger_usd, sovereign_index_b1, stripe_cash_usd, "
            "stripe_inbound_pending_usd, delta_usd, synced_at) VALUES (?, ?, ?, ?, ?, ?, ?);",
            (
                fa["id"],
                local_total,
                snapshot["equations"]["B1_TOTAL_SOVEREIGN_INDEX"],
                stripe_cash_usd,
                stripe_inbound_usd,
                delta_usd,
                synced_at,
            ),
        )
        conn.commit()

        return jsonify({
            "status": "RECONCILED",
            "financial_account_id": fa["id"],
            "connected_account": STRIPE_CONNECTED_ACCOUNT,
            "stripe_treasury_balance": {
                "cash_usd": stripe_cash_usd,
                "inbound_pending_usd": stripe_inbound_usd,
                "outbound_pending_usd": stripe_outbound_usd,
            },
            "local_ledger_summary": {
                "total_holdings_usd": local_total,
                "equations": snapshot["equations"],
                "delta_usd": delta_usd,
            },
            "synced_at": synced_at,
        }), 200
    except stripe.error.StripeError as exc:
        return jsonify({"status": "STRIPE_API_ERROR", "error": exc.user_message or str(exc)}), 502
    finally:
        conn.close()


init_db()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="127.0.0.1", port=port, debug=False)
