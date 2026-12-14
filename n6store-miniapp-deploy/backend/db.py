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
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
  source TEXT NOT NULL DEFAULT 'bot'  -- bot=机器人下单 / flash=闪租转账认单（telegram_id=0）
);
-- 能量闪租认单去重：tx_hash 主键，同一笔转账绝不重复发能量
CREATE TABLE IF NOT EXISTS flash_rent_txs(
  tx_hash TEXT PRIMARY KEY,
  sender_address TEXT NOT NULL, amount_sun INTEGER NOT NULL,
  product TEXT NOT NULL, order_id INTEGER,
  created_at INTEGER NOT NULL
);
-- 地址簿：用户常用波场地址，label 为 a/b/c… 短标签（机器人里快速下单）
-- 笔数套餐：绑定地址自动补能量。status: active/paused/exhausted/unbound
-- （unbind 只停补能量，remaining 保留、不退现金；同地址再买合并 remaining+total）。
-- last_refill_at 为 epoch 秒（冷却判断）；language 为通知语言 zh/en/vi。
CREATE TABLE IF NOT EXISTS energy_packages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  telegram_id INTEGER NOT NULL, address TEXT NOT NULL,
  total INTEGER NOT NULL DEFAULT 0, remaining INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active',
  last_refill_at INTEGER, language TEXT,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS address_book(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  telegram_id INTEGER NOT NULL, label TEXT NOT NULL, address TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE(telegram_id, label), UNIQUE(telegram_id, address)
);
-- 闪兑 USDT->TRX 认单去重与状态：tx_hash 主键，同一笔转账绝不重复发币。
-- status: pending（已认单，等汇率/发货）-> processing（N6 单已下）-> success /
-- failed_paid（已收款但发货失败/超上限/汇率超时，人工处理）/
-- below_min（低于最低闪兑额，不自动发货，人工处理）。
-- rate/fee_pct/trx_amount 为发货时实际使用的汇率/费率/发币量；order_id 为
-- trx_orders 领队子单 id（拆单时其余子单同 tx_hash）；created_at 为 epoch 秒（认单时刻）。
CREATE TABLE IF NOT EXISTS flash_exchange_txs(
  tx_hash TEXT PRIMARY KEY,
  sender TEXT NOT NULL, usdt_amount TEXT NOT NULL,
  rate TEXT, fee_pct TEXT, trx_amount TEXT,
  order_id INTEGER, status TEXT NOT NULL DEFAULT 'pending',
  note TEXT, created_at INTEGER NOT NULL
);
"""


def conn() -> sqlite3.Connection:
    c = sqlite3.connect(_path, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    # 存量库增量迁移（只加列，不动已有数据）：energy_orders.source
    cols = {r[1] for r in c.execute("PRAGMA table_info(energy_orders)")}
    if "source" not in cols:
        c.execute("ALTER TABLE energy_orders ADD COLUMN source TEXT NOT NULL DEFAULT 'bot'")
    # Batch 2 增量列：batch_id 批量子单分组；package_id 套餐补能量单关联
    if "batch_id" not in cols:
        c.execute("ALTER TABLE energy_orders ADD COLUMN batch_id TEXT")
    if "package_id" not in cols:
        c.execute("ALTER TABLE energy_orders ADD COLUMN package_id INTEGER")
    ucols = {r[1] for r in c.execute("PRAGMA table_info(users)")}
    if "language" not in ucols:
        c.execute("ALTER TABLE users ADD COLUMN language TEXT")
    c.commit()
    return c


DB = conn()


def q6(d: Decimal) -> str:
    return str(d.quantize(Decimal("0.000001")))


def get_user(tid: int, username: str = "", first_name: str = "", language: str = ""):
    with _lock:
        row = DB.execute("SELECT * FROM users WHERE telegram_id=?", (tid,)).fetchone()
        if row:
            if language and row["language"] != language:
                DB.execute("UPDATE users SET language=? WHERE telegram_id=?",
                           (language, tid))
                DB.commit()
                row = DB.execute("SELECT * FROM users WHERE telegram_id=?",
                                 (tid,)).fetchone()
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
                        status: str = "pending", source: str = "bot",
                        tx_hash: str = "", batch_id: str = "",
                        package_id=None) -> int:
    with _lock:
        cur = DB.execute(
            """INSERT INTO energy_orders
               (telegram_id,product,receive_address,price_trx,price_usdt,
                pay_method,pay_amount,status,out_trade_no,created_at,expires_at,
                source,tx_hash,batch_id,package_id)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (tid, product, receive_address, q6(price_trx),
             q6(price_usdt) if price_usdt is not None else None,
             pay_method,
             q6(pay_amount) if pay_amount is not None else None,
             status, out_trade_no, created_at, expires_at, source,
             tx_hash or None, batch_id or None, package_id))
        DB.commit()
        return cur.lastrowid


def get_energy_order(order_id: int):
    row = DB.execute("SELECT * FROM energy_orders WHERE id=?", (order_id,)).fetchone()
    return dict(row) if row else None


def pending_energy_orders():
    rows = DB.execute(
        "SELECT * FROM energy_orders WHERE status='pending' AND pay_method='trx' "
        "AND pay_amount IS NOT NULL ORDER BY id").fetchall()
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


# ---------- 能量闪租（flash_rent_txs 去重 + energy_orders source='flash'）----------
def create_flash_order(tx_hash: str, sender_address: str, amount_sun: int,
                       product: str, price_trx: Decimal, price_usdt,
                       out_trade_no: str, now: int):
    """闪租认单原子落库：flash_rent_txs 主键去重 + 建 paid 能量单（telegram_id=0，
    能量发给付款钱包 sender_address）。同一 tx 已处理返回 None，绝不重复发货。"""
    with _lock:
        try:
            DB.execute(
                "INSERT INTO flash_rent_txs(tx_hash,sender_address,amount_sun,"
                "product,created_at) VALUES(?,?,?,?,?)",
                (tx_hash, sender_address, amount_sun, product, now))
        except sqlite3.IntegrityError:
            DB.rollback()
            return None
        cur = DB.execute(
            """INSERT INTO energy_orders
               (telegram_id,product,receive_address,price_trx,price_usdt,
                pay_method,pay_amount,status,tx_hash,out_trade_no,
                created_at,expires_at,source)
               VALUES(0,?,?,?,?, 'flash',?, 'paid',?,?,?,?, 'flash')""",
            (product, sender_address, q6(price_trx),
             q6(price_usdt) if price_usdt is not None else None,
             q6(price_trx), tx_hash, out_trade_no, now, now))
        order_id = cur.lastrowid
        DB.execute("UPDATE flash_rent_txs SET order_id=? WHERE tx_hash=?",
                   (order_id, tx_hash))
        DB.commit()
        return order_id


# ---------- 地址簿（address_book）----------
ADDRESS_BOOK_CAP = 20


def list_address_book(tid: int):
    rows = DB.execute(
        "SELECT * FROM address_book WHERE telegram_id=? ORDER BY id",
        (tid,)).fetchall()
    return [dict(r) for r in rows]


def _next_label(taken: set) -> str:
    """自动标签：a-z 用完后 a1-z1、a2-z2…"""
    suffix = 0
    while True:
        for c in "abcdefghijklmnopqrstuvwxyz":
            label = c if suffix == 0 else f"{c}{suffix}"
            if label not in taken:
                return label
        suffix += 1


def add_address_book(tid: int, address: str, label: str = ""):
    """新增地址簿条目。成功返回 dict；失败返回错误码字符串：
    'full'（超上限）/ 'duplicate_address' / 'duplicate_label'。"""
    with _lock:
        rows = list_address_book(tid)
        if any(r["address"] == address for r in rows):
            return "duplicate_address"
        if len(rows) >= ADDRESS_BOOK_CAP:
            return "full"
        taken = {r["label"] for r in rows}
        if label:
            if label in taken:
                return "duplicate_label"
        else:
            label = _next_label(taken)
        cur = DB.execute(
            "INSERT INTO address_book(telegram_id,label,address) VALUES(?,?,?)",
            (tid, label, address))
        DB.commit()
        return {"id": cur.lastrowid, "telegram_id": tid,
                "label": label, "address": address}


def delete_address_book(tid: int, entry_id: int) -> bool:
    """仅删自己的条目；删到返回 True。"""
    with _lock:
        cur = DB.execute(
            "DELETE FROM address_book WHERE id=? AND telegram_id=?",
            (entry_id, tid))
        DB.commit()
        return cur.rowcount == 1


# ---------- Batch 2：批量子单 / 笔数套餐 ----------
def batch_energy_orders(batch_id: str):
    rows = DB.execute(
        "SELECT * FROM energy_orders WHERE batch_id=? ORDER BY id",
        (batch_id,)).fetchall()
    return [dict(r) for r in rows]


def address_book_by_label(tid: int, label: str):
    row = DB.execute(
        "SELECT * FROM address_book WHERE telegram_id=? AND label=?",
        (tid, label)).fetchone()
    return dict(row) if row else None


def list_packages(tid: int):
    rows = DB.execute(
        "SELECT * FROM energy_packages WHERE telegram_id=? ORDER BY id DESC",
        (tid,)).fetchall()
    return [dict(r) for r in rows]


def get_package(package_id: int):
    row = DB.execute("SELECT * FROM energy_packages WHERE id=?",
                     (package_id,)).fetchone()
    return dict(row) if row else None


def credit_package(tid: int, address: str, size: int, language: str,
                   now: int) -> dict:
    """套餐入账：同 (telegram_id,address) 已有未解绑套餐则合并
    remaining+total 并恢复 active；否则新建。"""
    with _lock:
        row = DB.execute(
            "SELECT * FROM energy_packages WHERE telegram_id=? AND address=? "
            "AND status!='unbound' ORDER BY id DESC LIMIT 1",
            (tid, address)).fetchone()
        if row:
            DB.execute(
                "UPDATE energy_packages SET total=total+?, remaining=remaining+?, "
                "status='active', language=?, updated_at=? WHERE id=?",
                (size, size, language or row["language"], now, row["id"]))
            DB.commit()
            return get_package(row["id"])
        cur = DB.execute(
            "INSERT INTO energy_packages(telegram_id,address,total,remaining,"
            "status,language,created_at,updated_at) "
            "VALUES(?,?,?,?,'active',?,?,?)",
            (tid, address, size, size, language or None, now, now))
        DB.commit()
        return get_package(cur.lastrowid)


def set_package_status(package_id: int, tid: int, status: str, now: int):
    """仅本人可改状态；返回更新后的行或 None。"""
    with _lock:
        cur = DB.execute(
            "UPDATE energy_packages SET status=?, updated_at=? "
            "WHERE id=? AND telegram_id=?", (status, now, package_id, tid))
        DB.commit()
        return get_package(package_id) if cur.rowcount == 1 else None


def active_packages():
    rows = DB.execute(
        "SELECT * FROM energy_packages WHERE status='active' AND remaining>0 "
        "ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def package_refills_since(package_id: int, since_epoch: int) -> int:
    row = DB.execute(
        "SELECT COUNT(*) AS n FROM energy_orders WHERE package_id=? "
        "AND source='package' AND created_at>=?",
        (package_id, since_epoch)).fetchone()
    return int(row["n"])


def package_inflight(package_id: int) -> bool:
    row = DB.execute(
        "SELECT 1 FROM energy_orders WHERE package_id=? AND source='package' "
        "AND status='processing' LIMIT 1", (package_id,)).fetchone()
    return row is not None


def claim_package_refill(package_id: int, now: int) -> bool:
    """补能量尝试占位：更新 last_refill_at（冷却从尝试时刻起算，
    防并发/重启重复补）。仅 active 且 remaining>0 时成功。"""
    with _lock:
        cur = DB.execute(
            "UPDATE energy_packages SET last_refill_at=?, updated_at=? "
            "WHERE id=? AND status='active' AND remaining>0",
            (now, now, package_id))
        DB.commit()
        return cur.rowcount == 1


def decrement_package(package_id: int, now: int):
    """TRXX 接受后原子扣 1 笔；扣到 0 置 exhausted。返回更新后行或 None。"""
    with _lock:
        cur = DB.execute(
            "UPDATE energy_packages SET remaining=remaining-1, updated_at=?, "
            "status=CASE WHEN remaining-1<=0 THEN 'exhausted' ELSE status END "
            "WHERE id=? AND remaining>0", (now, package_id))
        DB.commit()
        return get_package(package_id) if cur.rowcount == 1 else None


def refund_package_one(package_id: int, now: int):
    """补能量委托最终终止（供应商退款）时把 1 笔还给套餐。"""
    with _lock:
        cur = DB.execute(
            "UPDATE energy_packages SET remaining=remaining+1, updated_at=?, "
            "status=CASE WHEN status='exhausted' THEN 'active' ELSE status END "
            "WHERE id=? AND status!='unbound'", (now, package_id))
        DB.commit()
        return get_package(package_id) if cur.rowcount == 1 else None


# ---------- 闪兑 USDT->TRX（flash_exchange_txs 去重 + trx_orders 子单）----------
def claim_flash_exchange(tx_hash: str, sender: str, usdt_amount: Decimal,
                         now: int):
    """闪兑认单原子抢占：tx_hash 主键插入 pending 行。已处理过返回 None，
    绝不重复发币；抢到返回该行 dict。"""
    with _lock:
        try:
            DB.execute(
                "INSERT INTO flash_exchange_txs(tx_hash,sender,usdt_amount,"
                "status,created_at) VALUES(?,?,?,'pending',?)",
                (tx_hash, sender, q6(usdt_amount), now))
        except sqlite3.IntegrityError:
            DB.rollback()
            return None
        DB.commit()
        return get_flash_exchange(tx_hash)


def get_flash_exchange(tx_hash: str):
    row = DB.execute("SELECT * FROM flash_exchange_txs WHERE tx_hash=?",
                     (tx_hash,)).fetchone()
    return dict(row) if row else None


def open_flash_exchanges():
    """待推进的闪兑单（pending 等汇率/发货，processing 等 N6 终态/补拆单）。"""
    rows = DB.execute(
        "SELECT * FROM flash_exchange_txs "
        "WHERE status IN ('pending','processing') ORDER BY created_at").fetchall()
    return [dict(r) for r in rows]


def update_flash_exchange(tx_hash: str, status: str, rate=None, fee_pct=None,
                          trx_amount=None, order_id=None, note: str = "") -> None:
    with _lock:
        DB.execute(
            """UPDATE flash_exchange_txs SET status=?,
                 rate=COALESCE(?, rate), fee_pct=COALESCE(?, fee_pct),
                 trx_amount=COALESCE(?, trx_amount),
                 order_id=COALESCE(?, order_id), note=COALESCE(?, note)
               WHERE tx_hash=?""",
            (status,
             q6(rate) if rate is not None else None,
             q6(fee_pct) if fee_pct is not None else None,
             q6(trx_amount) if trx_amount is not None else None,
             order_id, note or None, tx_hash))
        DB.commit()


def get_trx_order_by_ext(ext_no: str):
    row = DB.execute("SELECT * FROM trx_orders WHERE external_order_no=?",
                     (ext_no,)).fetchone()
    return dict(row) if row else None


def trx_orders_by_tx_hash(tx_hash: str):
    rows = DB.execute(
        "SELECT * FROM trx_orders WHERE tx_hash=? ORDER BY id",
        (tx_hash,)).fetchall()
    return [dict(r) for r in rows]


def create_flash_trx_order(coin_amount: Decimal, to_address: str,
                           usdt_share: Decimal, tx_hash: str, ext_no: str,
                           now: int) -> int:
    """闪兑子单落 trx_orders（telegram_id=0，status=processing 直接发货；
    sell/pay_amount 为该子单分摊的 USDT 份额）。external_order_no 由
    tx_hash 确定性生成，崩溃重试同一单号，N6 幂等防重复发币。"""
    with _lock:
        cur = DB.execute(
            """INSERT INTO trx_orders
               (telegram_id,coin_amount,to_address,sell_amount,pay_amount,
                status,tx_hash,external_order_no,created_at,expires_at)
               VALUES(0,?,?,?,?, 'processing',?,?,?,?)""",
            (q6(coin_amount), to_address, q6(usdt_share), q6(usdt_share),
             tx_hash, ext_no, now, now))
        DB.commit()
        return cur.lastrowid
