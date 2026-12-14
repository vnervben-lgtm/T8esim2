"""SQLite 存储：用户内部钱包、交易、订单。金额一律用 Decimal 存为 TEXT（6 位小数），绝不用 float。"""
import sqlite3
import threading
from decimal import Decimal

from .config import DATABASE_URL

_lock = threading.RLock()  # 可重入：TRX 直付单选唯一金额+落库要在同一临界区完成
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
-- TRX 币直付订单（机器人 USDT-TRC20 按单付款）：pay_amount 带唯一尾数靠金额认单；
-- created_at/expires_at 为 epoch 秒（整数），方便过期与链上时间戳比对。
-- status: pending -> paid -> processing -> success / failed_paid（已收款但发货失败，人工退款）/ expired
CREATE TABLE IF NOT EXISTS trx_orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  telegram_id INTEGER NOT NULL,
  coin_amount TEXT NOT NULL, to_address TEXT NOT NULL,
  sell_amount TEXT NOT NULL, pay_amount TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  tx_hash TEXT, external_order_no TEXT, n6_order_id TEXT, note TEXT,
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
);
-- 能量租赁订单（机器人 /energy，TRXX 供货）：product=transfer/65k/131k；
-- pay_method=balance 扣内部余额（price_usdt），trx 为 TRX 直付（pay_amount 带唯一尾数靠金额认单）。
-- created_at/expires_at 为 epoch 秒。status: pending -> paid -> processing -> success /
-- failed（余额付发货失败已退款）/ failed_paid（已收款但发货失败，人工退款）/ expired
CREATE TABLE IF NOT EXISTS energy_orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  telegram_id INTEGER NOT NULL,
  product TEXT NOT NULL, receive_address TEXT NOT NULL,
  price_trx TEXT NOT NULL, price_usdt TEXT,
  pay_method TEXT NOT NULL, pay_amount TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  tx_hash TEXT, out_trade_no TEXT, trxx_serial TEXT,
  cost_sun INTEGER, note TEXT,
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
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


# ---------- TRX 直付订单（trx_orders）----------
def create_trx_order(tid: int, coin_amount: Decimal, to_address: str,
                     sell_amount: Decimal, pay_amount: Decimal,
                     ext_no: str, created_at: int, expires_at: int) -> int:
    with _lock:
        cur = DB.execute(
            """INSERT INTO trx_orders
               (telegram_id,coin_amount,to_address,sell_amount,pay_amount,status,
                external_order_no,created_at,expires_at)
               VALUES(?,?,?,?,?,'pending',?,?,?)""",
            (tid, q6(coin_amount), to_address, q6(sell_amount), q6(pay_amount),
             ext_no, created_at, expires_at))
        DB.commit()
        return cur.lastrowid


def get_trx_order(order_id: int):
    row = DB.execute("SELECT * FROM trx_orders WHERE id=?", (order_id,)).fetchone()
    return dict(row) if row else None


def pending_trx_orders():
    rows = DB.execute(
        "SELECT * FROM trx_orders WHERE status='pending' ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def processing_trx_orders():
    rows = DB.execute(
        "SELECT * FROM trx_orders WHERE status='processing' ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def pending_pay_amounts() -> set:
    rows = DB.execute(
        "SELECT pay_amount FROM trx_orders WHERE status='pending'").fetchall()
    return {r["pay_amount"] for r in rows}


def known_tx_hashes() -> set:
    rows = DB.execute(
        "SELECT tx_hash FROM trx_orders WHERE tx_hash IS NOT NULL AND tx_hash<>''").fetchall()
    return {r["tx_hash"] for r in rows}


def expire_trx_orders(now: int) -> int:
    with _lock:
        cur = DB.execute(
            "UPDATE trx_orders SET status='expired' WHERE status='pending' AND expires_at<?",
            (now,))
        DB.commit()
        return cur.rowcount


def claim_trx_order(order_id: int, tx_hash: str) -> bool:
    """pending -> paid 原子抢占（防轮询重复处理同一单）；抢到返回 True。"""
    with _lock:
        cur = DB.execute(
            "UPDATE trx_orders SET status='paid', tx_hash=? WHERE id=? AND status='pending'",
            (tx_hash, order_id))
        DB.commit()
        return cur.rowcount == 1


def update_trx_order(order_id: int, status: str, n6_id: str = "", note: str = "") -> None:
    with _lock:
        DB.execute(
            "UPDATE trx_orders SET status=?, n6_order_id=?, note=? WHERE id=?",
            (status, n6_id or None, note or None, order_id))
        DB.commit()


# ---------- 能量租赁订单（energy_orders）----------
def create_energy_order(tid: int, product: str, receive_address: str,
                        price_trx: Decimal, price_usdt, pay_method: str,
                        pay_amount, out_trade_no: str,
                        created_at: int, expires_at: int,
                        status: str = "pending") -> int:
    with _lock:
        cur = DB.execute(
            """INSERT INTO energy_orders
               (telegram_id,product,receive_address,price_trx,price_usdt,
                pay_method,pay_amount,status,out_trade_no,created_at,expires_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (tid, product, receive_address, q6(price_trx),
             q6(price_usdt) if price_usdt is not None else None,
             pay_method,
             q6(pay_amount) if pay_amount is not None else None,
             status, out_trade_no, created_at, expires_at))
        DB.commit()
        return cur.lastrowid


def get_energy_order(order_id: int):
    row = DB.execute("SELECT * FROM energy_orders WHERE id=?", (order_id,)).fetchone()
    return dict(row) if row else None


def pending_energy_orders():
    rows = DB.execute(
        "SELECT * FROM energy_orders WHERE status='pending' AND pay_method='trx' "
        "ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def processing_energy_orders():
    rows = DB.execute(
        "SELECT * FROM energy_orders WHERE status='processing' ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def pending_energy_pay_amounts() -> set:
    rows = DB.execute(
        "SELECT pay_amount FROM energy_orders WHERE status='pending' "
        "AND pay_amount IS NOT NULL").fetchall()
    return {r["pay_amount"] for r in rows}


def known_energy_tx_hashes() -> set:
    rows = DB.execute(
        "SELECT tx_hash FROM energy_orders WHERE tx_hash IS NOT NULL AND tx_hash<>''").fetchall()
    return {r["tx_hash"] for r in rows}


def expire_energy_orders(now: int) -> int:
    with _lock:
        cur = DB.execute(
            "UPDATE energy_orders SET status='expired' WHERE status='pending' "
            "AND pay_method='trx' AND expires_at<?",
            (now,))
        DB.commit()
        return cur.rowcount


def claim_energy_order(order_id: int, tx_hash: str) -> bool:
    """pending -> paid 原子抢占（防轮询重复处理同一单）；抢到返回 True。"""
    with _lock:
        cur = DB.execute(
            "UPDATE energy_orders SET status='paid', tx_hash=? WHERE id=? AND status='pending'",
            (tx_hash, order_id))
        DB.commit()
        return cur.rowcount == 1


def update_energy_order(order_id: int, status: str, trxx_serial: str = "",
                        cost_sun=None, note: str = "") -> None:
    with _lock:
        DB.execute(
            """UPDATE energy_orders SET status=?,
                 trxx_serial=COALESCE(?, trxx_serial),
                 cost_sun=COALESCE(?, cost_sun),
                 note=COALESCE(?, note)
               WHERE id=?""",
            (status, trxx_serial or None, cost_sun, note or None, order_id))
        DB.commit()
