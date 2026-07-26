"""SQLite persistence: trades, positions, equity history, run log."""
import sqlite3
from datetime import datetime, timezone

from ..config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    strategy TEXT NOT NULL,
    venue TEXT NOT NULL,
    market_id TEXT NOT NULL,
    token_id TEXT NOT NULL,
    market_name TEXT,
    side TEXT NOT NULL,
    contracts REAL NOT NULL,
    avg_price REAL NOT NULL,
    cost_usd REAL NOT NULL,
    fee_usd REAL NOT NULL DEFAULT 0,
    group_id TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS positions (
    venue TEXT NOT NULL,
    market_id TEXT NOT NULL,
    token_id TEXT NOT NULL,
    market_name TEXT,
    strategy TEXT NOT NULL,
    contracts REAL NOT NULL,
    cost_usd REAL NOT NULL,
    outcome_index INTEGER DEFAULT 0,
    opened_ts TEXT,
    PRIMARY KEY (venue, market_id, token_id)
);
CREATE TABLE IF NOT EXISTS settlements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    venue TEXT NOT NULL,
    market_id TEXT NOT NULL,
    token_id TEXT NOT NULL,
    market_name TEXT,
    strategy TEXT,
    contracts REAL NOT NULL,
    cost_usd REAL NOT NULL,
    payout_usd REAL NOT NULL,
    pnl_usd REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS equity (
    ts TEXT PRIMARY KEY,
    cash REAL NOT NULL,
    positions_value REAL NOT NULL,
    equity REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runlog (
    ts TEXT NOT NULL,
    level TEXT NOT NULL,
    msg TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def get_state(conn, key: str, default: float | None = None) -> float | None:
    row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(conn, key: str, value: float) -> None:
    conn.execute(
        "INSERT INTO state(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def log(conn, msg: str, level: str = "INFO") -> None:
    conn.execute("INSERT INTO runlog(ts, level, msg) VALUES(?,?,?)", (now(), level, msg))
    print(f"[{now()}] {level} {msg}", flush=True)
