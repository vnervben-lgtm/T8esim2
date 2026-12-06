"""SQLite 存储：用户内部钱包、交易、订单。金额一律用 Decimal 存为 TEXT（6 位小数），绝不用 float。"""
import sqlite3
import threading
from decimal import Decimal

from .config import DATABASE_URL

_lock = threading.Lock()
_path = DATABASE_URL.replace("sqlite:///", "").replace("sqlite://", "") or "n6store.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  telegram_id INTEGER PRIMARY KEY,
  username TEXT, first_name TEXT,
  balance TEXT NOT NULL DEFAULT '0.000000',
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS transactions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  telegram_id INTEGER NOT NULL, kind TEXT NOT NULL,
  amount TEXT NOT NULL, balance_after TEXT NOT NULL,
  ref TEXT, note TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  telegram_id INTEGER NOT NULL,
  external_order_no TEXT UNIQUE NOT NULL,
  n6_order_id TEXT, product_code TEXT NOT NULL, plan_code TEXT,
  target TEXT, quantity INTEGER,
  amount TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'created',
  raw TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS recharges(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  telegram_id INTEGER NOT NULL, amount TEXT NOT NULL,
  chain TEXT, address TEXT, tx_hash TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def conn() -> sqlite3.Connection:
    c = sqlite3.connect(_path, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c


DB = conn()


def q6(d: Decimal) -> str:
    return str(d.quantize(Decimal("0.000001")))


def get_user(tid: int, username: str = "", first_name: str = ""):
    with _lock:
        row = DB.execute("SELECT * FROM users WHERE telegram_id=?", (tid,)).fetchone()
        if row:
            return dict(row)
        DB.execute(
            "INSERT INTO users(telegram_id,username,first_name) VALUES(?,?,?)",
            (tid, username or "", first_name or ""),
        )
        DB.commit()
        return {"telegram_id": tid, "username": username or "", "first_name": first_name or "",
                "balance": "0.000000"}


def balance(tid: int) -> Decimal:
    u = get_user(tid)
    return Decimal(u["balance"])


def adjust_balance(tid: int, delta: Decimal, kind: str, ref: str = "", note: str = "") -> Decimal:
    """原子扣/加余额（delta 可正可负）；余额不足返回 None。"""
    with _lock:
        row = DB.execute("SELECT balance FROM users WHERE telegram_id=?", (tid,)).fetchone()
        cur = Decimal(row["balance"]) if row else Decimal("0")
        new = cur + delta
        if new < 0:
            return None
        DB.execute("UPDATE users SET balance=? WHERE telegram_id=?", (q6(new), tid))
        DB.execute(
            "INSERT INTO transactions(telegram_id,kind,amount,balance_after,ref,note) VALUES(?,?,?,?,?,?)",
            (tid, kind, q6(delta), q6(new), ref, note),
        )
        DB.commit()
        return new


def save_order(tid: int, ext_no: str, product: str, plan: str, target: str,
               qty, amount: Decimal, status: str = "created",
               n6_id: str = "", raw: str = "") -> None:
    with _lock:
        DB.execute(
            """INSERT OR REPLACE INTO orders
               (telegram_id,external_order_no,n6_order_id,product_code,plan_code,target,quantity,amount,status,raw)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (tid, ext_no, n6_id, product, plan, target, qty, q6(amount), status, raw),
        )
        DB.commit()


def update_order_status(ext_no: str, status: str, n6_id: str = "", raw: str = "") -> None:
    with _lock:
        if n6_id:
            DB.execute("UPDATE orders SET status=?, n6_order_id=?, raw=? WHERE external_order_no=?",
                       (status, n6_id, raw, ext_no))
        else:
            DB.execute("UPDATE orders SET status=?, raw=? WHERE external_order_no=?",
                       (status, raw, ext_no))
        DB.commit()


def list_orders(tid: int, limit: int = 50):
    rows = DB.execute(
        "SELECT * FROM orders WHERE telegram_id=? ORDER BY id DESC LIMIT ?",
        (tid, limit)).fetchall()
    return [dict(r) for r in rows]


def list_transactions(tid: int, limit: int = 50):
    rows = DB.execute(
        "SELECT * FROM transactions WHERE telegram_id=? ORDER BY id DESC LIMIT ?",
        (tid, limit)).fetchall()
    return [dict(r) for r in rows]
