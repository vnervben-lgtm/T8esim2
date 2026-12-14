"""N6Store Mini App 后端（FastAPI）。
流程：用户先在本站充值内部余额（USDT-TRC20，人工确认 v1）-> 用内部余额下单 -> 后端用店主 N6 钱包向 N6Store 下单发货。
金额一律 Decimal（6 位小数字符串），绝不用 float。N6 下单用 external_order_no 幂等，超时用同一单号重发/反查。
运行：.venv/bin/uvicorn backend.app:app --host 0.0.0.0 --port 8000
"""
import copy
import html
import json
import mimetypes
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import (Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN,
                     ROUND_HALF_UP)

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import db
from .auth import get_user_from_request
from .config import (ADMIN_IDS, ALLOW_DEV_AUTH, ENERGY_PRICE_131K_TRX,
                     ENERGY_PRICE_65K_TRX, ENERGY_PRICE_TRANSFER_TRX,
                     FLASH_EXCHANGE_ADDRESS, FLASH_EXCHANGE_FEE_PCT,
                     FLASH_EXCHANGE_MAX_USDT, FLASH_EXCHANGE_MIN_USDT,
                     FLASH_RENT_ENABLED, FLASH_TIER1_TRX, FLASH_TIER2_TRX,
                     MARKUP_PCT, MINI_APP_URL, N6_API_KEY,
                     PACKAGE_MAX_REFILLS_PER_DAY, PACKAGE_PRICE_TRX,
                     PACKAGE_REFILL_COOLDOWN_MIN, PORT,
                     RECHARGE_TRC20_ADDRESS, TELEGRAM_BOT_TOKEN,
                     TRONGRID_API_KEY, TRX_BOT_TOKEN, TRX_MARKUP_PCT)
from .n6_client import N6Client, N6Error, dec6
from .tron import hex_to_base58_address, valid_tron_address
from .trxx_client import TrxxClient, TrxxError

app = FastAPI(title="N6Store Mini App Backend", version="1.0.0")
n6 = N6Client()
trxx = TrxxClient()
_products_cache = {"at": 0, "data": None}

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


def _auth(request: Request, body: dict | None = None):
    init_data = ""
    if body and isinstance(body.get("initData"), str):
        init_data = body["initData"]
    u = get_user_from_request(request.headers, init_data)
    if not u:
        raise HTTPException(401, "未登录：请从 Telegram Mini App 内打开（initData 校验失败）")
    return u  # (telegram_id, username, first_name)


def _admin(request: Request, body: dict | None = None):
    u = _auth(request, body)
    if u[0] not in ADMIN_IDS:
        raise HTTPException(403, "仅管理员可用")
    return u


def _money(v) -> Decimal:
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        raise HTTPException(400, "金额格式错误（USDT 十进制字符串）")
    if d <= 0 or d != d.quantize(Decimal("0.000001")):
        raise HTTPException(400, "金额必须 > 0 且最多 6 位小数")
    return d


def _ext_no(prefix: str = "U") -> str:
    # external_order_no：≤64 字符，仅字母/数字/._:-，全账号唯一
    return f"{prefix}-{int(time.time())}-{uuid.uuid4().hex[:12]}"


def sell_price(cost, pct: Decimal | None = None) -> Decimal:
    """售价 = N6 成本 x (1 + pct/100)，pct 缺省为全店 MARKUP_PCT（TRX 币传 TRX_MARKUP_PCT）。
    Decimal 运算，6 位小数四舍五入。"""
    p = MARKUP_PCT if pct is None else pct
    return (Decimal(str(cost)) * (Decimal(1) + p / Decimal(100))).quantize(
        Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _markup_price_value(v):
    try:
        return dec6(sell_price(v))
    except (InvalidOperation, ValueError):
        return v


def _markup_products(data):
    """商品列表售价：返回 marked-up 的深拷贝，绝不改动 _products_cache 里的 N6 原价
    （下单 handler 读同一份缓存算成本，改了它会重复加价）。"""
    out = copy.deepcopy(data)
    if not isinstance(out, dict):
        return out
    for item in out.get("items", []) or []:
        if not isinstance(item, dict):
            continue
        for plan in (item.get("plans") or {}).values():
            if isinstance(plan, dict) and plan.get("price") is not None:
                plan["price"] = _markup_price_value(plan["price"])
        for ch in (item.get("channels") or {}).values():
            if not isinstance(ch, dict):
                continue
            for plan in (ch.get("plans") or {}).values():
                if isinstance(plan, dict) and plan.get("price") is not None:
                    plan["price"] = _markup_price_value(plan["price"])
    return out


def _markup_gas_catalog(data):
    """链上手续费目录：只对 fee.min（USDT 最低手续费）加利润；rate / network_fee_estimate
    是币价和链上费用估算，不是售价，不动。"""
    out = copy.deepcopy(data)
    fee = out.get("fee") if isinstance(out, dict) else None
    if isinstance(fee, dict) and fee.get("min") is not None:
        fee["min"] = _markup_price_value(fee["min"])
    return out


def _markup_xiaohao_catalog(data):
    """长期接码目录：每个套餐的 price 加利润。"""
    out = copy.deepcopy(data)
    if isinstance(out, dict):
        for p in out.get("plans", []) or []:
            if isinstance(p, dict) and p.get("price") is not None:
                p["price"] = _markup_price_value(p["price"])
    return out


def _options_packages(opts):
    """从续费选项响应（可能包在 data/result 里）中取出套餐列表。"""
    d = opts
    if isinstance(d, dict):
        d = d.get("data") or d.get("result") or d
    if not isinstance(d, dict):
        return []
    for key in ("packages", "options", "items", "plans"):
        if isinstance(d.get(key), list):
            return d[key]
    return []


def _markup_renewal_options(data):
    """续费选项售价：套餐列表里每个套餐的 price/amount/total 加利润。"""
    out = copy.deepcopy(data)
    for p in _options_packages(out):
        if isinstance(p, dict):
            for k in ("price", "amount", "total"):
                if p.get(k) is not None:
                    p[k] = _markup_price_value(p[k])
    if not _options_packages(out) and isinstance(out, dict):
        inner = out.get("data") or out.get("result") or out
        if isinstance(inner, dict) and inner.get("price") is not None:
            inner["price"] = _markup_price_value(inner["price"])
    return out


def _renewal_cost_price(payload):
    """服务端重查续费选项，返回与 payload product_code 匹配的套餐的 N6 成本价；
    查不到（N6 异常或套餐不在列表里）返回 None。"""
    try:
        opts = n6.renewal_options(order_id=payload.get("order_id", "") or "",
                                  iccid=payload.get("iccid", "") or "")
    except N6Error:
        return None
    code = payload.get("product_code") or payload.get("code") or payload.get("plan_code")
    for p in _options_packages(opts):
        if isinstance(p, dict) and (p.get("product_code") or p.get("code") or p.get("plan_code")) == code:
            v = p.get("price", p.get("amount", p.get("total")))
            if v is not None:
                try:
                    return Decimal(str(v))
                except InvalidOperation:
                    return None
    return None


def _products_live():
    now = time.time()
    if _products_cache["data"] and now - _products_cache["at"] < 60:
        return _products_cache["data"]
    try:
        data = n6.products()
    except N6Error as e:
        if _products_cache["data"]:
            return _products_cache["data"]
        raise HTTPException(e.http_status, f"N6 商品接口失败: {e.code} {e.message}")
    _products_cache.update(at=now, data=data)
    return data


def _find_plan(products: dict, product_code: str, plan_code: str):
    for item in products.get("items", []):
        if item.get("code") != product_code:
            continue
        if item.get("status") not in ("active", None):
            return None, None, "product_unavailable"
        plan = (item.get("plans") or {}).get(plan_code)
        if plan:
            if plan.get("maintenance"):
                return item, plan, "under_maintenance"
            if plan.get("metadata", {}).get("available") is False:
                return item, plan, "product_unavailable"
            return item, plan, None
    return None, None, "product_not_found"


def _poll_n6_order(order_id: str, tries: int = 3):
    """轮询到终态（success/failed/refunded/partial_success），否则返回当前状态。"""
    last = None
    for _ in range(tries):
        last = n6.get_order(order_id, sync=True)
        if last.get("status") in ("success", "failed", "refunded", "partial_success"):
            return last
        time.sleep(2)
    return last or {}


@app.get("/api/health")
def health():
    return {"ok": True, "n6_configured": n6.configured, "base_url": n6.base_url,
            "recharge_chain": "USDT-TRC20",
            "recharge_address_set": bool(RECHARGE_TRC20_ADDRESS),
            "energy_configured": trxx.configured,
            "flash_rent_enabled": bool(FLASH_RENT_ENABLED and trxx.configured
                                       and RECHARGE_TRC20_ADDRESS),
            "flash_exchange_enabled": bool(FLASH_EXCHANGE_ADDRESS)}


@app.get("/api/products")
def products():
    # 返回售价（N6 成本 x 1.30）；_products_cache 里的原价不动，下单仍按成本算
    return _markup_products(_products_live())


@app.get("/api/gas/catalog")
def gas_catalog():
    try:
        return _markup_gas_catalog(n6.gas_catalog())
    except N6Error as e:
        raise HTTPException(e.http_status, f"{e.code}: {e.message}")


@app.get("/api/xiaohao/catalog")
def xiaohao_catalog():
    try:
        return _markup_xiaohao_catalog(n6.xiaohao_catalog())
    except N6Error as e:
        raise HTTPException(e.http_status, f"{e.code}: {e.message}")


# ---------- 用户钱包 ----------
@app.get("/api/user/me")
def me(request: Request):
    tid, username, first = _auth(request)
    u = db.get_user(tid, username, first)
    return {"telegram_id": tid, "username": u["username"], "balance": u["balance"],
            "recharge_chain": "USDT-TRC20", "recharge_address": RECHARGE_TRC20_ADDRESS}


@app.get("/api/user/transactions")
def transactions(request: Request, limit: int = 50):
    tid, _, _ = _auth(request)
    return {"items": db.list_transactions(tid, min(limit, 100))}


# ---------- 充值：USDT-TRC20（v1 人工确认）----------
@app.post("/api/user/recharge-request")
async def recharge_request(request: Request):
    body = await request.json()
    tid, username, first = _auth(request, body)
    if not RECHARGE_TRC20_ADDRESS:
        raise HTTPException(500, "店主未配置 TRC20 收款地址（RECHARGE_TRC20_ADDRESS）")
    amount = _money(body.get("amount"))
    txid = (body.get("txid") or body.get("tx_hash") or "").strip()
    if txid and not re.fullmatch(r"[0-9a-fA-F]{64}", txid):
        raise HTTPException(400, "TRC20 交易哈希应为 64 位十六进制（可先不填，转账后再补）")
    with db._lock:
        cur = db.DB.execute(
            "INSERT INTO recharges(telegram_id,amount,chain,address,tx_hash,status) "
            "VALUES(?,?,?,?,?, 'pending')",
            (tid, dec6(amount), "USDT-TRC20", RECHARGE_TRC20_ADDRESS, txid or ""))
        rid = cur.lastrowid
        db.DB.commit()
    return {"recharge_id": rid, "status": "pending", "amount": dec6(amount),
            "chain": "USDT-TRC20", "address": RECHARGE_TRC20_ADDRESS,
            "note": "请按金额向该地址转账 USDT-TRC20，并在到账后提交交易哈希；管理员确认后余额到账。链上自动核对（Tronscan/TronGrid）为后续可选步骤，v1 为人工确认。"}


@app.get("/api/user/recharges")
def my_recharges(request: Request):
    tid, _, _ = _auth(request)
    rows = db.DB.execute(
        "SELECT * FROM recharges WHERE telegram_id=? ORDER BY id DESC LIMIT 50", (tid,)).fetchall()
    return {"items": [dict(r) for r in rows]}


@app.post("/api/admin/recharge-confirm")
async def recharge_confirm(request: Request):
    """管理员确认一笔用户充值并上账。v1 人工核对：请先在 Tronscan 上核对 txid、地址、金额一致后再确认。
    未来可接 Tronscan/TronGrid API 自动核对（TRONGRID_API_KEY），见 README。"""
    body = await request.json()
    _admin(request, body)
    rid = body.get("recharge_id")
    with db._lock:
        row = db.DB.execute("SELECT * FROM recharges WHERE id=?", (rid,)).fetchone()
        if not row:
            raise HTTPException(404, "recharge_not_found")
        if row["status"] != "pending":
            return {"recharge_id": rid, "status": row["status"], "note": "该笔已处理过，不重复上账"}
        amount = Decimal(row["amount"])
        db.DB.execute("UPDATE recharges SET status='confirmed' WHERE id=?", (rid,))
        db.DB.commit()
    new_bal = db.adjust_balance(row["telegram_id"], amount, "recharge",
                                ref=f"recharge:{rid}", note="USDT-TRC20 充值（人工确认）")
    return {"recharge_id": rid, "status": "confirmed",
            "telegram_id": row["telegram_id"], "amount": dec6(amount),
            "balance_after": dec6(new_bal)}


# ---------- 下单（内部余额 -> N6Store）----------
@app.post("/api/user/buy")
async def buy(request: Request):
    body = await request.json()
    tid, username, first = _auth(request, body)
    product = (body.get("product_code") or "").strip()
    plan = (body.get("plan_code") or "").strip()
    if product not in ("telegram_premium", "telegram_stars", "esim", "gas", "xiaohao", "xiaohao_renew"):
        raise HTTPException(400, "product_code 不支持")
    products = _products_live()
    amount = None
    params: dict = {}
    markup_pct = None  # 缺省全店 MARKUP_PCT；gas tron（TRX 币）用 TRX_MARKUP_PCT

    if product == "telegram_premium":
        months = int(body.get("months") or 0)
        if months not in (3, 6, 12):
            raise HTTPException(400, "invalid_plan：Premium 仅支持 3 / 6 / 12 个月")
        plan_code = {3: "3m", 6: "6m", 12: "12m"}[months]
        _, p, err = _find_plan(products, "telegram_premium", plan_code)
        if err:
            raise HTTPException(400 if err != "under_maintenance" else 503, err)
        channel = body.get("channel") or "official"
        if channel == "lowprice":
            prem = next((i for i in products.get("items", []) if i.get("code") == "telegram_premium"), {})
            low = (prem.get("channels") or {}).get("lowprice", {})
            lp = (low.get("plans") or {}).get(plan_code)
            if not lp:
                raise HTTPException(400, "channel_unavailable：低价渠道暂不提供该月份，请用官方渠道")
            amount = Decimal(lp["price"])
        else:
            amount = Decimal(p["price"])
        target = (body.get("username") or "").lstrip("@")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", target or ""):
            raise HTTPException(400, "invalid_username：4-32 位，字母开头")
        params = {"months": months, "username": target, "channel": channel}
    elif product == "telegram_stars":
        qty = int(body.get("quantity") or 0)
        if not 50 <= qty <= 50000:
            raise HTTPException(400, "invalid_quantity：Stars 数量须在 50-50000 之间")
        _, p, err = _find_plan(products, "telegram_stars", "custom")
        if err:
            raise HTTPException(400 if err != "under_maintenance" else 503, err)
        amount = Decimal(p["price"]) * qty
        target = (body.get("username") or "").lstrip("@")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", target or ""):
            raise HTTPException(400, "invalid_username")
        params = {"username": target, "quantity": qty}
    elif product == "esim":
        if not plan:
            raise HTTPException(400, "eSIM 请传 plan_code（套餐编码）")
        _, p, err = _find_plan(products, "esim", plan)
        if err:
            raise HTTPException(400 if err != "under_maintenance" else 503, err)
        amount = Decimal(p["price"])
        params = {"product_code": plan}
        target = ""
    elif product == "gas":
        # 先报价再下单：quoted_total 原样带回，涨价会报 422 price_changed，需重新报价
        chain = body.get("chain", "tron")
        address = body.get("to_address") or body.get("address") or ""
        coin_amount = str(body.get("coin_amount") or body.get("amount") or "")
        package = body.get("package") or body.get("package_id") or "custom"
        if not address or not coin_amount:
            raise HTTPException(400, "gas 需要 to_address 和 coin_amount")
        try:
            quote = n6.gas_quote(chain, address, package_id=package, coin_amount=coin_amount)
        except N6Error as e:
            raise HTTPException(e.http_status, f"{e.code}: {e.message}")
        quoted = quote.get("total") or quote.get("quoted_total") or quote.get("price")
        if quoted is None:
            raise HTTPException(502, "gas 报价返回异常，请重试")
        amount = Decimal(str(quoted))
        params = {"chain": chain, "package": package, "amount": coin_amount,
                  "to_address": address, "quoted_total": str(quoted)}
        target = address
        if str(chain).lower() == "tron":
            markup_pct = TRX_MARKUP_PCT
    elif product in ("xiaohao", "xiaohao_renew"):
        try:
            catalog = n6.xiaohao_catalog()
        except N6Error as e:
            raise HTTPException(e.http_status, f"{e.code}: {e.message}")
        plans = {p["id"]: p for p in catalog.get("plans", [])}
        p = plans.get(plan)
        if not p:
            raise HTTPException(400, "invalid_plan：套餐不存在或已维护")
        if product == "xiaohao":
            size = int(body.get("size") or 1)
            if not 1 <= size <= int(catalog.get("max_size") or 10):
                raise HTTPException(400, "size 超出范围")
            amount = Decimal(str(p["price"])) * size
            params = {"plan": plan, "size": size, "quoted_price": str(p["price"])}
            target = ""
        else:
            number = (body.get("number") or "").strip()
            if not number:
                raise HTTPException(400, "续费需要 number（你的号码）")
            amount = Decimal(str(p["price"]))
            params = {"number": number, "plan": plan, "quoted_price": str(p["price"])}
            target = number

    amount = Decimal(dec6(amount))
    # 售价 = N6 成本 x (1 + 利润率)，只加一次；N6 下单仍按成本价，利润留在内部余额系统
    # （gas tron 是 TRX 币，走 TRX_MARKUP_PCT，其余全店 MARKUP_PCT）
    amount = sell_price(amount, markup_pct)
    ext_no = _ext_no("U")
    # 预扣内部余额（失败即原路退回）
    new_bal = db.adjust_balance(tid, -amount, "buy_reserve", ref=ext_no,
                                note=f"下单预扣 {product}/{plan or ''}")
    if new_bal is None:
        raise HTTPException(402, "内部余额不足，请先充值（USDT-TRC20）")
    db.save_order(tid, ext_no, product, plan, params.get("username") or params.get("to_address")
                  or params.get("number") or "", params.get("quantity"),
                  amount, status="created")
    payload = {"product_code": product, "params": params, "external_order_no": ext_no}
    try:
        result = n6.create_order(payload)
    except N6Error as e:
        if e.code == "try_again":
            # 同一单号原样重试一次（幂等，不会重复扣款）
            try:
                result = n6.create_order(payload)
            except N6Error as e2:
                db.adjust_balance(tid, amount, "buy_refund", ref=ext_no, note=f"N6 下单失败退款：{e2.code}")
                db.update_order_status(ext_no, "failed", raw=json.dumps({"error": e2.code}, ensure_ascii=False))
                raise HTTPException(e2.http_status, f"{e2.code}: {e2.message}")
        else:
            db.adjust_balance(tid, amount, "buy_refund", ref=ext_no, note=f"N6 下单失败退款：{e.code}")
            db.update_order_status(ext_no, "failed", raw=json.dumps({"error": e.code}, ensure_ascii=False))
            raise HTTPException(e.http_status, f"{e.code}: {e.message}")

    n6_id = result.get("order_id") or result.get("id") or ""
    status = result.get("status", "processing")
    db.update_order_status(ext_no, status, n6_id=n6_id,
                           raw=json.dumps(result, ensure_ascii=False))
    if status in ("failed", "refunded"):
        # N6 已自动退款到店主钱包；内部余额同步退回用户
        db.adjust_balance(tid, amount, "buy_refund", ref=ext_no, note="N6 订单失败/退款")
    elif status == "processing":
        # 轮询到终态（最多约 6 秒；仍在 processing 也返回，由前端/机器人继续查单）
        try:
            final = _poll_n6_order(n6_id, tries=3)
            status = final.get("status", status)
            db.update_order_status(ext_no, status, n6_id=n6_id,
                                   raw=json.dumps(final, ensure_ascii=False))
            if status in ("failed", "refunded"):
                db.adjust_balance(tid, amount, "buy_refund", ref=ext_no, note="N6 订单失败/退款")
            result = final
        except N6Error:
            pass
    return {"external_order_no": ext_no, "n6_order_id": n6_id, "status": status,
            "amount": dec6(amount), "balance_after": dec6(db.balance(tid)),
            "items": result.get("items", []), "raw": result}


@app.get("/api/user/orders")
def my_orders(request: Request, limit: int = 50):
    tid, _, _ = _auth(request)
    return {"items": db.list_orders(tid, min(limit, 100))}


@app.get("/api/user/orders/{ext_no}")
def order_detail(request: Request, ext_no: str, sync: bool = False):
    tid, _, _ = _auth(request)
    rows = db.list_orders(tid, 100)
    mine = next((r for r in rows if r["external_order_no"] == ext_no), None)
    if not mine:
        raise HTTPException(404, "order_not_found")
    result = {"local": mine}
    if mine.get("n6_order_id"):
        try:
            result["n6"] = n6.get_order(mine["n6_order_id"], sync=sync)
            if sync and result["n6"].get("status"):
                db.update_order_status(ext_no, result["n6"]["status"],
                                       n6_id=mine["n6_order_id"],
                                       raw=json.dumps(result["n6"], ensure_ascii=False))
        except N6Error as e:
            result["n6_error"] = f"{e.code}: {e.message}"
    return result


# ---------- TRX 币（机器人卖币，N6 gas tron 供货）----------
# 售价 = N6 gas 成本 x (1 + TRX_MARKUP_PCT/100)，与全店 MARKUP_PCT 分开。
# 两种付款：balance 扣内部余额；usdt 按单直付 USDT-TRC20，金额带唯一尾数，
# 后台轮询 TronGrid 按金额认单，匹配后自动向 N6 下单发货，30 分钟未付过期。

TRX_MIN_AMOUNT = Decimal("1")
TRX_MAX_AMOUNT = Decimal("1600")
TRX_ORDER_TTL_SECONDS = 30 * 60
USDT_TRC20_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRONGRID_BASE = "https://api.trongrid.io"


def _coin_str(coin_amount: Decimal) -> str:
    s = dec6(coin_amount)
    return s.rstrip("0").rstrip(".") if "." in s else s


def _trx_validate(body: dict):
    """校验 coin_amount（1-1600 TRX）与 to_address（波场地址+校验和）。"""
    try:
        coin_amount = Decimal(str(body.get("coin_amount")))
    except (InvalidOperation, ValueError):
        raise HTTPException(400, "invalid_amount：coin_amount 应为数字（TRX 数量）")
    if not coin_amount.is_finite() or coin_amount != coin_amount.quantize(Decimal("0.000001")):
        raise HTTPException(400, "invalid_amount：coin_amount 最多 6 位小数")
    if coin_amount < TRX_MIN_AMOUNT or coin_amount > TRX_MAX_AMOUNT:
        raise HTTPException(400, "invalid_amount：TRX 数量须在 1-1600 之间")
    to_address = (body.get("to_address") or "").strip()
    if not valid_tron_address(to_address):
        raise HTTPException(400, "invalid_address：波场地址无效（T 开头 34 位，校验和不对）")
    return coin_amount, to_address


def _trx_quote(coin_amount: Decimal, to_address: str):
    """向 N6 实时报价，返回 (成本总额, 售价, quoted_total 原样字符串)。"""
    try:
        quote = n6.gas_quote("tron", to_address, package_id="custom",
                             coin_amount=_coin_str(coin_amount))
    except N6Error as e:
        raise HTTPException(e.http_status, f"{e.code}: {e.message}")
    quoted = quote.get("total") or quote.get("quoted_total") or quote.get("price")
    if quoted is None:
        raise HTTPException(502, "gas 报价返回异常，请重试")
    cost = Decimal(dec6(quoted))
    return cost, sell_price(cost, TRX_MARKUP_PCT), str(quoted)


def _trx_create_n6_order(coin_amount: Decimal, to_address: str,
                         quoted_total: str, ext_no: str):
    """向 N6 下 gas 订单（try_again 同单号重试一次），processing 时轮询到终态。
    返回 (status, n6_order_id, result)；N6 明确报错时抛 N6Error。"""
    payload = {"product_code": "gas",
               "params": {"chain": "tron", "package": "custom",
                          "amount": _coin_str(coin_amount),
                          "to_address": to_address, "quoted_total": quoted_total},
               "external_order_no": ext_no}
    try:
        result = n6.create_order(payload)
    except N6Error as e:
        if e.code != "try_again":
            raise
        result = n6.create_order(payload)  # 同一单号原样重试（幂等）
    n6_id = result.get("order_id") or result.get("id") or ""
    status = result.get("status", "processing")
    if status == "processing" and n6_id:
        try:
            final = _poll_n6_order(n6_id, tries=3)
            if final.get("status"):
                status, result = final["status"], final
        except N6Error:
            pass  # 查单失败不等于下单失败，保持 processing 后续再查
    return status, n6_id, result


@app.post("/api/trx/quote")
async def trx_quote(request: Request):
    body = await request.json()
    _auth(request, body)
    coin_amount, to_address = _trx_validate(body)
    cost, price, _ = _trx_quote(coin_amount, to_address)
    return {"coin_amount": _coin_str(coin_amount), "to_address": to_address,
            "cost_total": dec6(cost), "sell_price": dec6(price),
            "markup_pct": str(TRX_MARKUP_PCT)}


def _trx_order_balance(tid: int, coin_amount: Decimal, to_address: str,
                       price: Decimal, quoted_total: str):
    """内部余额付款：预扣 -> N6 下单 -> 失败原路退款（与 /api/user/buy 同一安全模式）。"""
    ext_no = _ext_no("TRX")
    new_bal = db.adjust_balance(tid, -price, "buy_reserve", ref=ext_no,
                                note=f"买 TRX 预扣 {_coin_str(coin_amount)} TRX")
    if new_bal is None:
        raise HTTPException(402, "内部余额不足，请先充值（USDT-TRC20）")
    db.save_order(tid, ext_no, "gas", "custom", to_address, None, price, status="created")
    try:
        status, n6_id, result = _trx_create_n6_order(coin_amount, to_address,
                                                     quoted_total, ext_no)
    except N6Error as e:
        db.adjust_balance(tid, price, "buy_refund", ref=ext_no,
                          note=f"TRX 下单失败退款：{e.code}")
        db.update_order_status(ext_no, "failed",
                               raw=json.dumps({"error": e.code}, ensure_ascii=False))
        return {"status": "failed", "error": e.code, "message": e.message,
                "external_order_no": ext_no, "amount": dec6(price),
                "coin_amount": _coin_str(coin_amount), "to_address": to_address,
                "balance_after": dec6(db.balance(tid))}
    db.update_order_status(ext_no, status, n6_id=n6_id,
                           raw=json.dumps(result, ensure_ascii=False))
    if status in ("failed", "refunded"):
        db.adjust_balance(tid, price, "buy_refund", ref=ext_no, note="TRX 订单失败/退款")
    return {"status": status, "external_order_no": ext_no, "n6_order_id": n6_id,
            "amount": dec6(price), "coin_amount": _coin_str(coin_amount),
            "to_address": to_address, "balance_after": dec6(db.balance(tid))}


def _unique_tail_amount(sell: Decimal, taken: set) -> Decimal:
    """售价 + 第 6 位小数唯一尾数（0.000100-0.000999），与 taken 里的待付金额不撞。
    调用方须持有 db._lock 并在同一临界区落库，避免并发选到同一金额。"""
    base, tail = sell, secrets.randbelow(900) + 100
    for _ in range(9000):
        candidate = (base + Decimal(tail) * Decimal("0.000001")).quantize(Decimal("0.000001"))
        if dec6(candidate) not in taken:
            return candidate
        tail += 1
        if tail > 999:
            tail, base = 100, base + Decimal("0.001")
    raise HTTPException(503, "当前待付订单过多，请稍后再试")


def _trx_unique_pay_amount(sell: Decimal) -> Decimal:
    return _unique_tail_amount(sell, db.pending_pay_amounts())


def _trx_order_usdt(tid: int, coin_amount: Decimal, to_address: str, price: Decimal):
    """USDT 直付：落 pending 单（售价在下单时按实时报价固定），等链上到账认单发货。"""
    now = int(time.time())
    expires_at = now + TRX_ORDER_TTL_SECONDS
    ext_no = _ext_no("TRX")
    with db._lock:
        pay_amount = _trx_unique_pay_amount(price)
        order_id = db.create_trx_order(tid, coin_amount, to_address, price, pay_amount,
                                       ext_no, now, expires_at)
    return {"order_id": order_id, "status": "pending", "pay_method": "usdt",
            "coin_amount": _coin_str(coin_amount), "to_address": to_address,
            "sell_price": dec6(price), "pay_amount": dec6(pay_amount),
            "pay_address": RECHARGE_TRC20_ADDRESS,
            "expires_at": expires_at, "expires_in_seconds": TRX_ORDER_TTL_SECONDS}


@app.post("/api/trx/order")
async def trx_order(request: Request):
    body = await request.json()
    tid, username, first = _auth(request, body)
    db.get_user(tid, username, first)
    coin_amount, to_address = _trx_validate(body)
    pay_method = (body.get("pay_method") or "").strip()
    if pay_method not in ("balance", "usdt"):
        raise HTTPException(400, "pay_method 须为 balance 或 usdt")
    if pay_method == "usdt" and not RECHARGE_TRC20_ADDRESS:
        raise HTTPException(500, "店主未配置 TRC20 收款地址（RECHARGE_TRC20_ADDRESS）")
    _, price, quoted_total = _trx_quote(coin_amount, to_address)  # 下单时实时报价固定售价
    if pay_method == "balance":
        return _trx_order_balance(tid, coin_amount, to_address, price, quoted_total)
    return _trx_order_usdt(tid, coin_amount, to_address, price)


@app.get("/api/trx/order/{order_id}")
def trx_order_detail(request: Request, order_id: int):
    tid, _, _ = _auth(request)
    row = db.get_trx_order(order_id)
    if not row or row["telegram_id"] != tid:
        raise HTTPException(404, "order_not_found")
    row["pay_address"] = RECHARGE_TRC20_ADDRESS
    row["expires_at_iso"] = datetime.fromtimestamp(
        row["expires_at"], timezone.utc).isoformat()
    return row


# ---- TRX 直付认单轮询（TronGrid）----
def _trongrid_transfers(address: str | None = None):
    """拉指定地址（缺省收款地址）最近 50 笔 USDT-TRC20 入账。"""
    address = address or RECHARGE_TRC20_ADDRESS
    headers = {"TRON-API-KEY": TRONGRID_API_KEY} if TRONGRID_API_KEY else {}
    r = httpx.get(
        f"{TRONGRID_BASE}/v1/accounts/{address}/transactions/trc20",
        params={"only_to": "true", "limit": 50,
                "contract_address": USDT_TRC20_CONTRACT},
        headers=headers, timeout=20)
    r.raise_for_status()
    return r.json().get("data", []) or []


def _trx_fulfill(order: dict):
    """已收款订单向 N6 下单发货；任何失败置 failed_paid，等管理员人工退款。"""
    coin_amount = Decimal(order["coin_amount"])
    try:
        # 发货前重新报价；价格小幅波动也照常发货（售价已含利润缓冲）
        _, _, quoted_total = _trx_quote(coin_amount, order["to_address"])
        status, n6_id, result = _trx_create_n6_order(
            coin_amount, order["to_address"], quoted_total, order["external_order_no"])
    except HTTPException as e:
        db.update_trx_order(order["id"], "failed_paid", note=f"发货报价失败：{e.detail}")
        return
    except N6Error as e:
        db.update_trx_order(order["id"], "failed_paid",
                            note=f"N6 下单失败：{e.code} {e.message}")
        return
    if status in ("failed", "refunded"):
        db.update_trx_order(order["id"], "failed_paid", n6_id=n6_id,
                            note=f"N6 订单 {status}，需人工退款")
        return
    final = "success" if status in ("success", "partial_success") else "processing"
    db.update_trx_order(order["id"], final, n6_id=n6_id,
                        note="partial_success" if status == "partial_success" else "")
    db.save_order(order["telegram_id"], order["external_order_no"], "gas", "custom",
                  order["to_address"], None, Decimal(order["sell_amount"]),
                  status=status, n6_id=n6_id,
                  raw=json.dumps(result, ensure_ascii=False))


def _trx_recheck_processing(order: dict):
    """processing 单复查 N6 终态：成功置 success，失败置 failed_paid。"""
    if not order.get("n6_order_id"):
        return
    try:
        result = n6.get_order(order["n6_order_id"], sync=True)
    except N6Error:
        return
    status = result.get("status")
    if status in ("success", "partial_success"):
        db.update_trx_order(order["id"], "success", n6_id=order["n6_order_id"])
        db.update_order_status(order["external_order_no"], status,
                               n6_id=order["n6_order_id"],
                               raw=json.dumps(result, ensure_ascii=False))
    elif status in ("failed", "refunded"):
        db.update_trx_order(order["id"], "failed_paid", n6_id=order["n6_order_id"],
                            note=f"N6 订单 {status}，需人工退款")
        db.update_order_status(order["external_order_no"], status,
                               n6_id=order["n6_order_id"],
                               raw=json.dumps(result, ensure_ascii=False))


def _trx_poll_once(now: int | None = None):
    """轮询一轮：过期清理 -> processing 复查 -> TronGrid 按金额认单发货。永不抛异常。"""
    now = int(time.time()) if now is None else now
    try:
        db.expire_trx_orders(now)
        for order in db.processing_trx_orders():
            _trx_recheck_processing(order)
        pending = db.pending_trx_orders()
        if not pending or not RECHARGE_TRC20_ADDRESS:
            return
        transfers = _trongrid_transfers()
        known = db.known_tx_hashes() | db.known_energy_tx_hashes()
        for order in pending:
            want = int((Decimal(order["pay_amount"]) * Decimal(10) ** 6)
                       .to_integral_value())
            earliest_ms = (order["created_at"] - 120) * 1000  # 容忍时钟/出块偏差
            for t in transfers:
                tx_id = t.get("transaction_id") or ""
                if not tx_id or tx_id in known:
                    continue
                if t.get("to") and t["to"] != RECHARGE_TRC20_ADDRESS:
                    continue
                try:
                    value, ts_ms = int(t.get("value")), int(t.get("block_timestamp"))
                except (TypeError, ValueError):
                    continue
                if value != want or ts_ms < earliest_ms:
                    continue
                if db.claim_trx_order(order["id"], tx_id):  # pending->paid 原子抢占
                    known.add(tx_id)
                    print(f"[trx-poller] order {order['id']} paid tx={tx_id}, fulfilling")
                    _trx_fulfill(db.get_trx_order(order["id"]))
                break
    except Exception as e:  # 轮询绝不能拖垮主服务
        print(f"[trx-poller] error: {e!r}")


# ---------- 波场能量租赁（机器人 /energy，TRXX 供货）----------
# 零售价 TRX 计价（ENERGY_PRICE_*_TRX）；内部余额付款按 N6 gas 目录 TRON 汇率
# 换算 USDT 扣款，TRX 直付按唯一尾数金额认单（TronGrid 原生转账轮询）。
# TRXX Key/Secret 未配置时功能未启用：接口 503 energy_not_configured。

ENERGY_ORDER_TTL_SECONDS = 30 * 60
ENERGY_PRODUCT_PRICES = {  # product -> 零售价（TRX）
    "transfer": ENERGY_PRICE_TRANSFER_TRX,   # 单笔笔数：131k 能量够转 1 次 USDT
    "65k": ENERGY_PRICE_65K_TRX,             # 65,000 能量 / 1 小时
    "131k": ENERGY_PRICE_131K_TRX,           # 131,000 能量 / 1 小时
}
ENERGY_PRODUCT_AMOUNT = {"65k": 65000, "131k": 131000}
_rate_cache = {"at": 0.0, "rate": None}


def _rate_value(v):
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() and d > 0 else None


def _find_tron_rate(node):
    """在 N6 gas 目录里递归找 TRON 条目的 rate（USDT/TRX），结构容错：
    列表条目带 chain/code/symbol/name，或以链名为键的字典。"""
    if isinstance(node, dict):
        for k, v in node.items():
            if str(k).lower() in ("tron", "trx") and isinstance(v, dict):
                r = _rate_value(v.get("rate"))
                if r is not None:
                    return r
        ident = str(node.get("chain") or node.get("code")
                    or node.get("symbol") or node.get("name") or "").lower()
        if ident in ("tron", "trx"):
            r = _rate_value(node.get("rate"))
            if r is not None:
                return r
        for v in node.values():
            r = _find_tron_rate(v)
            if r is not None:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _find_tron_rate(v)
            if r is not None:
                return r
    return None


def _trx_usdt_rate():
    """TRX/USDT 汇率（N6 gas 目录 TRON rate），缓存 60 秒；拿不到返回 None。"""
    now = time.time()
    if _rate_cache["rate"] is not None and now - _rate_cache["at"] < 60:
        return _rate_cache["rate"]
    try:
        rate = _find_tron_rate(n6.gas_catalog())
    except Exception:
        return None
    if rate is not None:
        _rate_cache.update(at=now, rate=rate)
    return rate


def _energy_price_usdt(price_trx: Decimal, rate):
    if rate is None:
        return None
    return (price_trx * rate).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _energy_require_configured():
    if not trxx.configured:
        raise HTTPException(503, "energy_not_configured")


@app.get("/api/energy/products")
def energy_products(request: Request):
    _auth(request)
    _energy_require_configured()
    rate = _trx_usdt_rate()
    items = []
    for code, price_trx in ENERGY_PRODUCT_PRICES.items():
        price_usdt = _energy_price_usdt(price_trx, rate)
        items.append({"product": code, "price_trx": dec6(price_trx),
                      "price_usdt": dec6(price_usdt) if price_usdt is not None else None})
    return {"items": items, "trx_usdt_rate": dec6(rate) if rate is not None else None}


def _energy_status_map(status):
    """TRXX status -> 本地状态：40 完成 / 30,31,32 委托中 / 0,41,43 终止失败；
    10/20 等中间态按处理中，靠复查推进。无法解析返回 None。"""
    try:
        s = int(status)
    except (TypeError, ValueError):
        return None
    if s == 40:
        return "success"
    if s in (0, 41, 43):
        return "failed"
    return "processing"


def _energy_query_status(serial: str):
    if not serial:
        return None
    try:
        return _energy_status_map(trxx.query_order(serial).get("status"))
    except TrxxError:
        return None


def _energy_fulfill(order: dict) -> str:
    """向 TRXX 下单发货（余额付/直付共用）。成功或委托中置 success/processing
    并写 orders 历史；失败置 failed_paid（余额付由调用方改 failed 并退款）。
    返回最终 status。"""
    product, address = order["product"], order["receive_address"]
    if product == "package":  # 笔数套餐直付认单：入账 remaining，不委托能量
        try:
            meta = json.loads(order.get("note") or "{}")
            size = int(meta.get("size") or 0)
        except (ValueError, TypeError):
            size = 0
        if size <= 0:
            db.update_energy_order(order["id"], "failed_paid",
                                   note="套餐订单 size 异常，需人工处理")
            return "failed_paid"
        pkg = db.credit_package(order["telegram_id"], address, size,
                                str(meta.get("language") or ""),
                                int(time.time()))
        with db._lock:
            db.DB.execute(
                "UPDATE energy_orders SET status='success', package_id=? "
                "WHERE id=?", (pkg["id"], order["id"]))
            db.DB.commit()
        amount_usdt = order.get("price_usdt")
        if amount_usdt is None:
            conv = _energy_price_usdt(Decimal(order["price_trx"]),
                                      _trx_usdt_rate())
            amount_usdt = dec6(conv) if conv is not None else "0.000000"
        db.save_order(order["telegram_id"], order["out_trade_no"], "energy",
                      "package", address, size, Decimal(amount_usdt),
                      status="success", n6_id=f"package:{pkg['id']}",
                      raw=json.dumps({"package_id": pkg["id"], "size": size}))
        return "success"
    try:
        if product == "transfer":
            resp = trxx.create_per_transfer(address, out_trade_no=order["out_trade_no"])
        else:
            resp = trxx.create_energy(ENERGY_PRODUCT_AMOUNT[product], "1H", address,
                                      out_trade_no=order["out_trade_no"])
    except TrxxError as e:
        db.update_energy_order(order["id"], "failed_paid",
                               note=f"TRXX 下单失败 errno={e.errno} {e.message}")
        return "failed_paid"
    serial = str(resp.get("serial") or "")
    cost_sun = resp.get("amount")
    try:
        cost_sun = int(cost_sun) if cost_sun is not None else None
    except (TypeError, ValueError):
        cost_sun = None
    # 下单成功即已发起委托；查一次状态，30+ 委托中也先报 processing，不等 40
    mapped = _energy_query_status(serial)
    if mapped == "failed":
        db.update_energy_order(order["id"], "failed_paid", trxx_serial=serial,
                               cost_sun=cost_sun, note="TRXX 订单终止/退款")
        return "failed_paid"
    final = mapped or "processing"
    db.update_energy_order(order["id"], final, trxx_serial=serial, cost_sun=cost_sun)
    amount_usdt = order.get("price_usdt")
    if amount_usdt is None:  # 直付时汇率不可用，发货时再试一次换算记历史
        conv = _energy_price_usdt(Decimal(order["price_trx"]), _trx_usdt_rate())
        amount_usdt = dec6(conv) if conv is not None else "0.000000"
    db.save_order(order["telegram_id"], order["out_trade_no"], "energy", product,
                  address, None, Decimal(amount_usdt), status=final, n6_id=serial,
                  raw=json.dumps(resp, ensure_ascii=False))
    return final


def _energy_order_balance(tid: int, product: str, receive_address: str,
                          price_trx: Decimal, price_usdt: Decimal):
    """内部余额付款：预扣 -> TRXX 发货 -> 失败原路退款（与 TRX 币同一安全模式）。"""
    now = int(time.time())
    ext_no = _ext_no("EN")
    new_bal = db.adjust_balance(tid, -price_usdt, "buy_reserve", ref=ext_no,
                                note=f"租能量预扣 {product}")
    if new_bal is None:
        raise HTTPException(402, "内部余额不足，请先充值（USDT-TRC20）")
    order_id = db.create_energy_order(
        tid, product, receive_address, price_trx, price_usdt, "balance", None,
        ext_no, now, now, status="paid")
    final = _energy_fulfill(db.get_energy_order(order_id))
    row = db.get_energy_order(order_id)
    if final == "failed_paid":
        db.adjust_balance(tid, price_usdt, "buy_refund", ref=ext_no,
                          note="能量发货失败退款")
        db.update_energy_order(order_id, "failed")
        final = "failed"
    return {"order_id": order_id, "status": final, "pay_method": "balance",
            "product": product, "receive_address": receive_address,
            "price_trx": dec6(price_trx), "price_usdt": dec6(price_usdt),
            "amount": dec6(price_usdt), "trxx_serial": row.get("trxx_serial"),
            "balance_after": dec6(db.balance(tid))}


def _energy_order_trx(tid: int, product: str, receive_address: str,
                      price_trx: Decimal, price_usdt):
    """TRX 直付：落 pending 单（应付金额带唯一尾数），等链上到账认单发货。"""
    now = int(time.time())
    expires_at = now + ENERGY_ORDER_TTL_SECONDS
    ext_no = _ext_no("EN")
    with db._lock:
        pay_amount = _unique_tail_amount(price_trx, db.pending_energy_pay_amounts())
        order_id = db.create_energy_order(
            tid, product, receive_address, price_trx, price_usdt, "trx",
            pay_amount, ext_no, now, expires_at)
    return {"order_id": order_id, "status": "pending", "pay_method": "trx",
            "product": product, "receive_address": receive_address,
            "price_trx": dec6(price_trx),
            "price_usdt": dec6(price_usdt) if price_usdt is not None else None,
            "pay_amount": dec6(pay_amount),
            "pay_address": RECHARGE_TRC20_ADDRESS,
            "expires_at": expires_at, "expires_in_seconds": ENERGY_ORDER_TTL_SECONDS}


@app.post("/api/energy/order")
async def energy_order(request: Request):
    body = await request.json()
    tid, username, first = _auth(request, body)
    _energy_require_configured()
    db.get_user(tid, username, first)
    product = (body.get("product") or "").strip()
    if product not in ENERGY_PRODUCT_PRICES:
        raise HTTPException(400, "invalid_product：product 须为 transfer/65k/131k")
    receive_address = (body.get("receive_address") or "").strip()
    if not valid_tron_address(receive_address):
        raise HTTPException(400, "invalid_address：波场地址无效（T 开头 34 位，校验和不对）")
    pay_method = (body.get("pay_method") or "").strip()
    if pay_method not in ("balance", "trx"):
        raise HTTPException(400, "pay_method 须为 balance 或 trx")
    if pay_method == "trx" and not RECHARGE_TRC20_ADDRESS:
        raise HTTPException(500, "店主未配置 TRC20 收款地址（RECHARGE_TRC20_ADDRESS）")
    price_trx = ENERGY_PRODUCT_PRICES[product]
    price_usdt = _energy_price_usdt(price_trx, _trx_usdt_rate())
    if pay_method == "balance":
        if price_usdt is None:
            raise HTTPException(400, "rate_unavailable：暂时无法换算 USDT 价格，请改用 TRX 直付")
        return _energy_order_balance(tid, product, receive_address, price_trx, price_usdt)
    return _energy_order_trx(tid, product, receive_address, price_trx, price_usdt)


@app.get("/api/energy/order/{order_id}")
def energy_order_detail(request: Request, order_id: int):
    tid, _, _ = _auth(request)
    row = db.get_energy_order(order_id)
    if not row or row["telegram_id"] != tid:
        raise HTTPException(404, "order_not_found")
    row["pay_address"] = RECHARGE_TRC20_ADDRESS
    row["expires_at_iso"] = datetime.fromtimestamp(
        row["expires_at"], timezone.utc).isoformat()
    return row


# ---- 能量直付认单轮询（TronGrid 原生 TRX 转账）----
def _trongrid_native_transfers():
    """拉收款地址最近 50 笔原生交易（only_to 过滤入账）。"""
    headers = {"TRON-API-KEY": TRONGRID_API_KEY} if TRONGRID_API_KEY else {}
    r = httpx.get(
        f"{TRONGRID_BASE}/v1/accounts/{RECHARGE_TRC20_ADDRESS}/transactions",
        params={"only_to": "true", "limit": 50},
        headers=headers, timeout=20)
    r.raise_for_status()
    return r.json().get("data", []) or []


def _native_transfer(t: dict):
    """解析 TronGrid 原生交易 -> (tx_id, amount_sun, ts_ms, sender_base58)；
    非 TransferContract 返回 None。raw_data 里地址多为 hex（41 开头）：
    to 若是 base58 再核对一遍（hex 靠 only_to 过滤）；owner 转 base58
    供闪租把能量发给付款钱包，解析不出为 None。"""
    try:
        contract = t["raw_data"]["contract"][0]
        if contract.get("type") != "TransferContract":
            return None
        value = contract["parameter"]["value"]
        to = value.get("to_address") or ""
        if to.startswith("T") and to != RECHARGE_TRC20_ADDRESS:
            return None
        sender = hex_to_base58_address(value.get("owner_address") or "")
        return (t.get("txID") or "", int(value["amount"]),
                int(t["block_timestamp"]), sender)
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _energy_recheck(order: dict):
    """processing 单复查 TRXX 终态：40 置 success；0/41/43 终止——
    余额付原子转移后退款（防重复退），直付置 failed_paid 人工退款。"""
    if not order.get("trxx_serial"):
        return
    try:
        data = trxx.query_order(order["trxx_serial"])
    except TrxxError:
        return
    mapped = _energy_status_map(data.get("status"))
    if mapped == "success":
        db.update_energy_order(order["id"], "success")
        db.update_order_status(order["out_trade_no"], "success",
                               n6_id=order["trxx_serial"],
                               raw=json.dumps(data, ensure_ascii=False))
    elif mapped == "failed":
        if order["pay_method"] == "balance":
            with db._lock:  # processing->failed 原子转移，只有抢到的一次退款
                cur = db.DB.execute(
                    "UPDATE energy_orders SET status='failed' "
                    "WHERE id=? AND status='processing'", (order["id"],))
                db.DB.commit()
                claimed = cur.rowcount == 1
            if claimed and order.get("price_usdt") is not None:
                db.adjust_balance(order["telegram_id"], Decimal(order["price_usdt"]),
                                  "buy_refund", ref=order["out_trade_no"],
                                  note="能量委托终止退款")
        elif order.get("source") == "package" and order.get("package_id"):
            db.update_energy_order(order["id"], "failed",
                                   note="补能量委托终止，笔数已还回套餐")
            db.refund_package_one(order["package_id"], int(time.time()))
        else:
            db.update_energy_order(order["id"], "failed_paid",
                                   note="TRXX 订单终止/退款，需人工退款")
        db.update_order_status(order["out_trade_no"], "failed",
                               n6_id=order["trxx_serial"],
                               raw=json.dumps(data, ensure_ascii=False))


def _energy_poll_once(now: int | None = None):
    """轮询一轮：过期清理 -> processing 复查 -> TronGrid 按金额认单发货。永不抛异常。"""
    now = int(time.time()) if now is None else now
    try:
        db.expire_energy_orders(now)
        for order in db.processing_energy_orders():
            _energy_recheck(order)
        pending = db.pending_energy_orders()
        if not pending or not RECHARGE_TRC20_ADDRESS or not trxx.configured:
            return
        transfers = _trongrid_native_transfers()
        known = db.known_energy_tx_hashes() | db.known_tx_hashes()
        for order in pending:
            want_sun = int((Decimal(order["pay_amount"]) * Decimal(10) ** 6)
                           .to_integral_value())
            earliest_ms = (order["created_at"] - 120) * 1000
            for t in transfers:
                parsed = _native_transfer(t)
                if not parsed:
                    continue
                tx_id, amount_sun, ts_ms, _sender = parsed
                if not tx_id or tx_id in known:
                    continue
                if amount_sun != want_sun or ts_ms < earliest_ms:
                    continue
                if db.claim_energy_order(order["id"], tx_id):
                    known.add(tx_id)
                    print(f"[energy-poller] order {order['id']} paid tx={tx_id}, fulfilling")
                    _energy_fulfill(db.get_energy_order(order["id"]))
                    if order.get("batch_id"):  # 批量：其余子单共用这笔付款
                        for child in db.batch_energy_orders(order["batch_id"]):
                            if child["id"] != order["id"] and \
                                    child["status"] == "pending":
                                db.update_energy_order(child["id"], "paid")
                                _energy_fulfill(db.get_energy_order(child["id"]))
                break
    except Exception as e:  # 轮询绝不能拖垮主服务
        print(f"[energy-poller] error: {e!r}")


# ---- 能量闪租（转账认单：精确金额 -> 自动给付款钱包委托能量）----
FLASH_WINDOW_SECONDS = 2 * 60 * 60  # 只认最近 2 小时的转账，避免重放历史


def _flash_tiers() -> dict:
    """金额档位（sun 整数精确相等）-> 能量产品。两档同价时档 2（131k）优先。"""
    return {int(FLASH_TIER1_TRX * Decimal(10) ** 6): "transfer",
            int(FLASH_TIER2_TRX * Decimal(10) ** 6): "131k"}


def _flash_enabled() -> bool:
    return bool(FLASH_RENT_ENABLED and trxx.configured and RECHARGE_TRC20_ADDRESS)


@app.get("/api/flash/info")
def flash_info(request: Request):
    _auth(request)
    return {"enabled": _flash_enabled(),
            "address": RECHARGE_TRC20_ADDRESS,
            "tiers": [{"amount_trx": dec6(FLASH_TIER1_TRX), "product": "transfer"},
                      {"amount_trx": dec6(FLASH_TIER2_TRX), "product": "131k"}]}


def _flash_poll_once(now: int | None = None):
    """闪租轮询一轮：收款地址原生 TRX 入账，金额精确命中档位 ->
    建 source='flash' 能量单（tx 主键去重）-> TRXX 发货给付款钱包。
    非档位金额/自己转自己/合约调用一律忽略；发货失败置 failed_paid 人工处理。
    永不抛异常。"""
    now = int(time.time()) if now is None else now
    try:
        if not _flash_enabled():
            return
        tiers = _flash_tiers()
        earliest_ms = (now - FLASH_WINDOW_SECONDS) * 1000
        for t in _trongrid_native_transfers():
            parsed = _native_transfer(t)
            if not parsed:
                continue
            tx_id, amount_sun, ts_ms, sender = parsed
            product = tiers.get(amount_sun)
            if not tx_id or product is None or ts_ms < earliest_ms:
                continue
            if not sender or sender == RECHARGE_TRC20_ADDRESS:
                continue
            price_trx = (FLASH_TIER1_TRX if product == "transfer"
                         else FLASH_TIER2_TRX)
            price_usdt = _energy_price_usdt(price_trx, _trx_usdt_rate())
            order_id = db.create_flash_order(
                tx_id, sender, amount_sun, product, price_trx, price_usdt,
                _ext_no("FL"), now)
            if order_id is None:  # 同一 tx 已处理过
                continue
            print(f"[flash-poller] tx={tx_id} {amount_sun} sun from {sender} "
                  f"-> order {order_id} ({product}), fulfilling")
            final = _energy_fulfill(db.get_energy_order(order_id))
            if final == "failed_paid":
                print(f"[flash-poller] order {order_id} FAILED_PAID tx={tx_id} "
                      f"sender={sender} amount_sun={amount_sun} — 需人工退款/补发")
    except Exception as e:  # 轮询绝不能拖垮主服务
        print(f"[flash-poller] error: {e!r}")



# ---- 闪兑 USDT->TRX（转账认单：USDT 进专用地址，TRX 自动打回转出地址）----
# 发币量 = USDT / 汇率 * (1 - 手续费%)，Decimal 向下取整 6 位（绝不多发）。
# 供货 N6 gas 成本 = 币量*汇率*1.04（4% 手续费），默认闪兑费 8% 保证利润为正。
# 汇率拿不到绝不发货：pending 等下一轮，超过 30 分钟仍无汇率置 failed_paid 人工处理。
FLASH_EXCHANGE_RATE_WAIT_SECONDS = 30 * 60
FLASH_EXCHANGE_EXAMPLES = (10, 50, 100, 500)


def _flash_exchange_enabled() -> bool:
    return bool(FLASH_EXCHANGE_ADDRESS)


def _flash_exchange_trx(usdt_amount: Decimal, rate: Decimal,
                        fee_pct: Decimal | None = None) -> Decimal:
    fee = FLASH_EXCHANGE_FEE_PCT if fee_pct is None else fee_pct
    return (usdt_amount / rate * (Decimal(1) - fee / Decimal(100))).quantize(
        Decimal("0.000001"), rounding=ROUND_DOWN)


def _split_trx_amount(total: Decimal) -> list:
    """拆成 N6 单笔上限（1600 TRX）内的子单：等分避免余数 <1 TRX 的碎单，
    子单之和与 total 精确相等，每单 1-1600。"""
    if total <= TRX_MAX_AMOUNT:
        return [total]
    n = int((total / TRX_MAX_AMOUNT).to_integral_value(rounding=ROUND_CEILING))
    chunk = (total / n).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    chunks = [chunk] * (n - 1)
    chunks.append(total - chunk * (n - 1))
    return chunks


@app.get("/api/flash-exchange/info")
def flash_exchange_info(request: Request):
    _auth(request)
    rate = _trx_usdt_rate()
    examples = []
    if rate is not None:
        for usdt in FLASH_EXCHANGE_EXAMPLES:
            if FLASH_EXCHANGE_MIN_USDT <= usdt <= FLASH_EXCHANGE_MAX_USDT:
                examples.append({
                    "usdt": dec6(usdt),
                    "trx": dec6(_flash_exchange_trx(Decimal(usdt), rate))})
    return {"enabled": _flash_exchange_enabled(),
            "address": FLASH_EXCHANGE_ADDRESS,
            "fee_pct": dec6(FLASH_EXCHANGE_FEE_PCT),
            "min_usdt": dec6(FLASH_EXCHANGE_MIN_USDT),
            "max_usdt": dec6(FLASH_EXCHANGE_MAX_USDT),
            "rate": dec6(rate) if rate is not None else None,
            "per_usdt_trx": (dec6(_flash_exchange_trx(Decimal(1), rate))
                             if rate is not None else None),
            "examples": examples}


@app.get("/api/flash-exchange/estimate")
def flash_exchange_estimate(request: Request, amount: str = ""):
    """数字估算器：发一个数字估算能换多少 TRX（与实际发货同一公式）。"""
    _auth(request)
    try:
        usdt = Decimal(str(amount))
    except (InvalidOperation, ValueError):
        raise HTTPException(400, "invalid_amount")
    if not usdt.is_finite() or usdt <= 0 or usdt > 100000:
        raise HTTPException(400, "invalid_amount")
    rate = _trx_usdt_rate()
    return {"enabled": _flash_exchange_enabled(),
            "address": FLASH_EXCHANGE_ADDRESS,
            "usdt": dec6(usdt),
            "trx": (dec6(_flash_exchange_trx(usdt, rate))
                    if rate is not None else None),
            "rate": dec6(rate) if rate is not None else None,
            "fee_pct": dec6(FLASH_EXCHANGE_FEE_PCT),
            "min_usdt": dec6(FLASH_EXCHANGE_MIN_USDT),
            "max_usdt": dec6(FLASH_EXCHANGE_MAX_USDT),
            "below_min": usdt < FLASH_EXCHANGE_MIN_USDT,
            "above_max": usdt > FLASH_EXCHANGE_MAX_USDT}


def _flash_exchange_fail(row: dict, note: str):
    db.update_flash_exchange(row["tx_hash"], "failed_paid", note=note)
    print(f"[flash-exchange] tx={row['tx_hash']} sender={row['sender']} "
          f"usdt={row['usdt_amount']} FAILED_PAID: {note} — 需人工处理")


def _flash_exchange_advance(row: dict, now: int):
    """推进一笔已认单闪兑：等汇率 -> 算发币量 -> 拆单经 N6 发货 -> 汇总状态。
    幂等：子单 external_order_no 由 tx_hash 确定性生成，已下子单不重下，
    崩溃/重启后可安全续跑，绝不重复发币。"""
    tx_hash, sender = row["tx_hash"], row["sender"]
    usdt = Decimal(row["usdt_amount"])
    if row["status"] == "pending":
        rate = _trx_usdt_rate()  # 缓存 60 秒内或刚拉取，拿不到返回 None
        if rate is None:
            if now - row["created_at"] > FLASH_EXCHANGE_RATE_WAIT_SECONDS:
                _flash_exchange_fail(row, "汇率不可用超过 30 分钟，未发货")
            return  # 无新鲜汇率绝不发货，下一轮重试
        trx_total = _flash_exchange_trx(usdt, rate)
        if trx_total < TRX_MIN_AMOUNT:
            db.update_flash_exchange(tx_hash, "processing", rate=rate,
                                     fee_pct=FLASH_EXCHANGE_FEE_PCT,
                                     trx_amount=trx_total)
            _flash_exchange_fail(row, f"应发 {trx_total} TRX 低于 N6 最低 1 TRX")
            return
        db.update_flash_exchange(tx_hash, "processing", rate=rate,
                                 fee_pct=FLASH_EXCHANGE_FEE_PCT,
                                 trx_amount=trx_total)
        row = db.get_flash_exchange(tx_hash)
    trx_total = Decimal(row["trx_amount"])
    chunks = _split_trx_amount(trx_total)
    children, leader_id, shares_done = [], None, Decimal("0")
    for i, chunk in enumerate(chunks):
        ext_no = f"FX-{tx_hash[:16]}-{i}"
        share = (usdt - shares_done if i == len(chunks) - 1 else
                 (usdt * chunk / trx_total).quantize(
                     Decimal("0.000001"), rounding=ROUND_HALF_UP))
        shares_done += share
        child = db.get_trx_order_by_ext(ext_no)
        if child is None:
            order_id = db.create_flash_trx_order(chunk, sender, share,
                                                 tx_hash, ext_no, now)
            if leader_id is None:
                leader_id = order_id
                db.update_flash_exchange(tx_hash, "processing",
                                         order_id=order_id)
            try:
                _, _, quoted_total = _trx_quote(chunk, sender)
                status, n6_id, result = _trx_create_n6_order(
                    chunk, sender, quoted_total, ext_no)
            except HTTPException as e:
                db.update_trx_order(order_id, "failed_paid",
                                    note=f"闪兑发货报价失败：{e.detail}")
                _flash_exchange_fail(row, f"子单 {i} 报价失败：{e.detail}")
                return
            except N6Error as e:
                db.update_trx_order(order_id, "failed_paid",
                                    note=f"闪兑 N6 下单失败：{e.code} {e.message}")
                _flash_exchange_fail(row, f"子单 {i} N6 下单失败：{e.code}")
                return
            if status in ("failed", "refunded"):
                db.update_trx_order(order_id, "failed_paid", n6_id=n6_id,
                                    note=f"闪兑 N6 订单 {status}，需人工退款")
                _flash_exchange_fail(row, f"子单 {i} N6 订单 {status}")
                return
            final = ("success" if status in ("success", "partial_success")
                     else "processing")
            db.update_trx_order(order_id, final, n6_id=n6_id,
                                note="partial_success"
                                if status == "partial_success" else "")
            db.save_order(0, ext_no, "gas", "flash_exchange", sender, None,
                          share, status=status, n6_id=n6_id,
                          raw=json.dumps(result, ensure_ascii=False))
            child = db.get_trx_order(order_id)
        children.append(child)
    if any(c["status"] == "failed_paid" for c in children):
        _flash_exchange_fail(row, "子单发货失败，需人工退款/补发")
    elif all(c["status"] == "success" for c in children):
        db.update_flash_exchange(tx_hash, "success",
                                 order_id=children[0]["id"])
        print(f"[flash-exchange] tx={tx_hash} {usdt} USDT -> "
              f"{trx_total} TRX to {sender} done ({len(chunks)} 单）")
    # 否则仍有 processing 子单：trx 轮询复查 N6 终态，下一轮再汇总


def _flash_exchange_poll_once(now: int | None = None):
    """闪兑轮询一轮：先推进已认单（等汇率/补拆单/汇总终态），再扫专用地址
    USDT-TRC20 入账认新单（tx 主键去重，只认最近 2 小时防重放历史）。
    低于最低额置 below_min、超上限置 failed_paid，均不自动发货。永不抛异常。"""
    now = int(time.time()) if now is None else now
    try:
        if not _flash_exchange_enabled():
            return
        for row in db.open_flash_exchanges():
            _flash_exchange_advance(row, now)
        earliest_ms = (now - FLASH_WINDOW_SECONDS) * 1000
        for t in _trongrid_transfers(FLASH_EXCHANGE_ADDRESS):
            tx_id = t.get("transaction_id") or ""
            sender = t.get("from") or ""
            if not tx_id or not valid_tron_address(sender):
                continue
            if sender == FLASH_EXCHANGE_ADDRESS:
                continue
            if t.get("to") and t["to"] != FLASH_EXCHANGE_ADDRESS:
                continue
            try:
                value = int(t.get("value"))
                ts_ms = int(t.get("block_timestamp"))
            except (TypeError, ValueError):
                continue
            if value <= 0 or ts_ms < earliest_ms:
                continue
            usdt = (Decimal(value) / Decimal(10) ** 6).quantize(
                Decimal("0.000001"))
            row = db.claim_flash_exchange(tx_id, sender, usdt, now)
            if row is None:  # 同一 tx 已处理过
                continue
            print(f"[flash-exchange] tx={tx_id} {usdt} USDT from {sender}")
            if usdt < FLASH_EXCHANGE_MIN_USDT:
                db.update_flash_exchange(
                    tx_id, "below_min",
                    note=f"低于最低闪兑额 {FLASH_EXCHANGE_MIN_USDT} USDT，"
                         "未自动发货，需人工处理")
                print(f"[flash-exchange] tx={tx_id} below min, manual")
                continue
            if usdt > FLASH_EXCHANGE_MAX_USDT:
                _flash_exchange_fail(
                    row, f"超过单笔上限 {FLASH_EXCHANGE_MAX_USDT} USDT，"
                         "未自动发货")
                continue
            _flash_exchange_advance(row, now)
    except Exception as e:  # 轮询绝不能拖垮主服务
        print(f"[flash-exchange] error: {e!r}")


# ---------- Batch 2：批量下单 / 地址簿简写 / 笔数套餐 ----------
# 批量设计：一批 = N 条 energy_orders 子单共用 batch_id；余额付逐个发货、
# 失败逐个退款；TRX 直付只有领队子单带唯一尾数 pay_amount，其余子单
# pay_amount=NULL 共用这笔付款，认单后逐个发货，失败子单置 failed_paid
# （已收款部分人工处理）。简写 a2 = 地址簿标签 a 的地址下 2 笔单笔能量，
# 余额付，复用批量余额发货（允许同地址重复）。
BATCH_MAX_ADDRESSES = 20
PACKAGE_SIZES = (10, 50, 100)
PACKAGE_REFILL_THRESHOLD = 64285  # 低于一次标准 USDT 转账所需能量就补


def _lang_of(request: Request) -> str:
    code = (request.headers.get("x-telegram-language") or "").lower()
    if code.startswith("zh"):
        return "zh"
    if code.startswith("vi"):
        return "vi"
    return "en"


def _energy_multi_balance(tid: int, product: str, addresses: list,
                          source: str, batch_id: str = ""):
    """余额付多单：总价一次预扣，逐个 TRXX 发货，失败逐个退款。
    返回 (results, total_usdt, refunded_usdt)。余额不足抛 402（未扣款）。"""
    price_trx = ENERGY_PRODUCT_PRICES[product]
    price_usdt = _energy_price_usdt(price_trx, _trx_usdt_rate())
    if price_usdt is None:
        raise HTTPException(400, "rate_unavailable：暂时无法换算 USDT 价格，请改用 TRX 直付")
    total_usdt = (price_usdt * len(addresses)).quantize(Decimal("0.000001"))
    ext_no = _ext_no("EN")
    new_bal = db.adjust_balance(tid, -total_usdt, "buy_reserve", ref=ext_no,
                                note=f"批量租能量预扣 {product} x{len(addresses)}")
    if new_bal is None:
        raise HTTPException(402, "insufficient_balance")
    now = int(time.time())
    results, refunded = [], Decimal("0")
    for address in addresses:
        child_ext = _ext_no("EN")
        order_id = db.create_energy_order(
            tid, product, address, price_trx, price_usdt, "balance", None,
            child_ext, now, now, status="paid", source=source,
            batch_id=batch_id)
        final = _energy_fulfill(db.get_energy_order(order_id))
        if final == "failed_paid":
            db.adjust_balance(tid, price_usdt, "buy_refund", ref=child_ext,
                              note="批量能量发货失败退款")
            db.update_energy_order(order_id, "failed")
            final, refunded = "failed", refunded + price_usdt
        results.append({"order_id": order_id, "address": address,
                        "status": final})
    return results, total_usdt, refunded


@app.post("/api/energy/batch")
async def energy_batch_order(request: Request):
    body = await request.json()
    tid, username, first = _auth(request, body)
    _energy_require_configured()
    db.get_user(tid, username, first, _lang_of(request))
    product = (body.get("product") or "").strip()
    if product not in ENERGY_PRODUCT_PRICES:
        raise HTTPException(400, "invalid_product：product 须为 transfer/65k/131k")
    raw = body.get("addresses") or []
    if not isinstance(raw, list):
        raise HTTPException(400, "invalid_addresses")
    valid, invalid, seen, dup = [], [], set(), 0
    for a in raw:
        a = str(a).strip()
        if not a:
            continue
        if not valid_tron_address(a):
            invalid.append(a)
        elif a in seen:
            dup += 1
        else:
            seen.add(a)
            valid.append(a)
    if len(valid) > BATCH_MAX_ADDRESSES:
        raise HTTPException(400, f"too_many_addresses：每批最多 {BATCH_MAX_ADDRESSES} 个")
    if len(valid) < 2:
        raise HTTPException(400, "invalid_addresses：批量至少 2 个有效地址")
    pay_method = (body.get("pay_method") or "").strip()
    if pay_method not in ("balance", "trx"):
        raise HTTPException(400, "pay_method 须为 balance 或 trx")
    price_trx = ENERGY_PRODUCT_PRICES[product]
    total_trx = (price_trx * len(valid)).quantize(Decimal("0.000001"))
    batch_id = _ext_no("BATCH")
    if pay_method == "balance":
        price_usdt = _energy_price_usdt(price_trx, _trx_usdt_rate())
        if price_usdt is None:
            raise HTTPException(400, "rate_unavailable：暂时无法换算 USDT 价格，请改用 TRX 直付")
        need = (price_usdt * len(valid)).quantize(Decimal("0.000001"))
        if db.balance(tid) < need:
            return JSONResponse(status_code=402, content={
                "detail": "insufficient_balance", "need_usdt": dec6(need),
                "balance": dec6(db.balance(tid))})
        results, total_usdt, refunded = _energy_multi_balance(
            tid, product, valid, "batch", batch_id)
        return {"batch_id": batch_id, "status": "done", "pay_method": "balance",
                "product": product, "count": len(valid),
                "invalid": invalid, "duplicates": dup,
                "price_trx_each": dec6(price_trx), "total_trx": dec6(total_trx),
                "total_usdt": dec6(total_usdt), "refunded_usdt": dec6(refunded),
                "results": results, "balance_after": dec6(db.balance(tid))}
    # TRX 直付：领队子单带唯一尾数，其余共用付款
    if not RECHARGE_TRC20_ADDRESS:
        raise HTTPException(500, "店主未配置 TRC20 收款地址（RECHARGE_TRC20_ADDRESS）")
    price_usdt = _energy_price_usdt(price_trx, _trx_usdt_rate())
    now = int(time.time())
    expires_at = now + ENERGY_ORDER_TTL_SECONDS
    with db._lock:
        pay_amount = _unique_tail_amount(total_trx,
                                         db.pending_energy_pay_amounts())
        leader_id = None
        for i, address in enumerate(valid):
            oid = db.create_energy_order(
                tid, product, address, price_trx, price_usdt, "trx",
                pay_amount if i == 0 else None, _ext_no("EN"), now,
                expires_at, source="batch", batch_id=batch_id)
            leader_id = leader_id or oid
    return {"batch_id": batch_id, "order_id": leader_id, "status": "pending",
            "pay_method": "trx", "product": product, "count": len(valid),
            "invalid": invalid, "duplicates": dup,
            "price_trx_each": dec6(price_trx), "total_trx": dec6(total_trx),
            "pay_amount": dec6(pay_amount),
            "pay_address": RECHARGE_TRC20_ADDRESS,
            "expires_at": expires_at,
            "expires_in_seconds": ENERGY_ORDER_TTL_SECONDS}


@app.get("/api/energy/batch/{batch_id}")
def energy_batch_detail(request: Request, batch_id: str):
    tid, _, _ = _auth(request)
    children = db.batch_energy_orders(batch_id)
    if not children or children[0]["telegram_id"] != tid:
        raise HTTPException(404, "batch_not_found")
    statuses = [c["status"] for c in children]
    if all(s == "expired" for s in statuses):
        status = "expired"
    elif any(s in ("pending", "paid", "processing") for s in statuses):
        status = "processing" if any(s != "pending" for s in statuses) \
            else "pending"
    else:
        status = "done"
    return {"batch_id": batch_id, "status": status,
            "results": [{"order_id": c["id"], "address": c["receive_address"],
                         "status": c["status"]} for c in children]}


_SHORTHAND_RE = re.compile(r"^([a-z][0-9]?)([0-9]{1,2})$")


@app.post("/api/energy/shorthand")
async def energy_shorthand(request: Request):
    """地址簿简写：a2 = 标签 a 地址下 2 笔单笔能量（余额付）。
    标签解析优先长标签（a12 先试 a1+2 笔，再试 a+12 笔）。
    标签不存在返回 404 + has_book，机器人据此决定静默还是提示。"""
    body = await request.json()
    tid, username, first = _auth(request, body)
    _energy_require_configured()
    db.get_user(tid, username, first, _lang_of(request))
    code = (body.get("code") or "").strip().lower()
    if not _SHORTHAND_RE.match(code):
        raise HTTPException(400, "invalid_code")
    candidates = []
    if len(code) >= 3 and code[1].isdigit():
        candidates.append((code[:2], code[2:]))
    candidates.append((code[:1], code[1:]))
    entry = count = None
    for label, num in candidates:
        if not num.isdigit():
            continue
        found = db.address_book_by_label(tid, label)
        if found:
            entry, count = found, int(num)
            break
    if not entry:
        return JSONResponse(status_code=404, content={
            "detail": "label_not_found",
            "has_book": bool(db.list_address_book(tid))})
    if count < 1 or count > BATCH_MAX_ADDRESSES:
        return JSONResponse(status_code=400, content={
            "detail": "count_out_of_range", "label": entry["label"],
            "address": entry["address"], "max": BATCH_MAX_ADDRESSES})
    price_trx = ENERGY_PRODUCT_PRICES["transfer"]
    price_usdt = _energy_price_usdt(price_trx, _trx_usdt_rate())
    if price_usdt is None:
        raise HTTPException(400, "rate_unavailable：暂时无法换算 USDT 价格")
    need = (price_usdt * count).quantize(Decimal("0.000001"))
    if db.balance(tid) < need:
        return JSONResponse(status_code=402, content={
            "detail": "insufficient_balance", "label": entry["label"],
            "address": entry["address"], "count": count,
            "need_usdt": dec6(need), "balance": dec6(db.balance(tid))})
    results, total_usdt, refunded = _energy_multi_balance(
        tid, "transfer", [entry["address"]] * count, "shorthand")
    return {"label": entry["label"], "address": entry["address"],
            "count": count, "results": results,
            "total_usdt": dec6(total_usdt), "refunded_usdt": dec6(refunded),
            "balance_after": dec6(db.balance(tid))}


# ---- 笔数套餐接口 ----
@app.get("/api/energy/package/info")
def package_info(request: Request):
    _auth(request)
    _energy_require_configured()
    rate = _trx_usdt_rate()
    per_usdt = _energy_price_usdt(PACKAGE_PRICE_TRX, rate)
    return {"price_trx_per_transfer": dec6(PACKAGE_PRICE_TRX),
            "price_usdt_per_transfer":
                dec6(per_usdt) if per_usdt is not None else None,
            "sizes": list(PACKAGE_SIZES),
            "trx_usdt_rate": dec6(rate) if rate is not None else None}


@app.get("/api/energy/packages")
def package_list(request: Request):
    tid, _, _ = _auth(request)
    return {"items": db.list_packages(tid)}


@app.post("/api/energy/package/order")
async def package_order(request: Request):
    body = await request.json()
    tid, username, first = _auth(request, body)
    _energy_require_configured()
    language = _lang_of(request)
    db.get_user(tid, username, first, language)
    address = (body.get("address") or "").strip()
    if not valid_tron_address(address):
        raise HTTPException(400, "invalid_address：波场地址无效（T 开头 34 位，校验和不对）")
    try:
        size = int(body.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size not in PACKAGE_SIZES:
        raise HTTPException(400, f"invalid_size：size 须为 {PACKAGE_SIZES}")
    pay_method = (body.get("pay_method") or "").strip()
    if pay_method not in ("balance", "trx"):
        raise HTTPException(400, "pay_method 须为 balance 或 trx")
    total_trx = (PACKAGE_PRICE_TRX * size).quantize(Decimal("0.000001"))
    total_usdt = _energy_price_usdt(total_trx, _trx_usdt_rate())
    now = int(time.time())
    if pay_method == "balance":
        if total_usdt is None:
            raise HTTPException(400, "rate_unavailable：暂时无法换算 USDT 价格，请改用 TRX 直付")
        ext_no = _ext_no("PKG")
        new_bal = db.adjust_balance(tid, -total_usdt, "buy_reserve",
                                    ref=ext_no,
                                    note=f"买笔数套餐 {size} 笔预扣")
        if new_bal is None:
            return JSONResponse(status_code=402, content={
                "detail": "insufficient_balance",
                "need_usdt": dec6(total_usdt),
                "balance": dec6(db.balance(tid))})
        pkg = db.credit_package(tid, address, size, language, now)
        order_id = db.create_energy_order(
            tid, "package", address, total_trx, total_usdt, "balance", None,
            ext_no, now, now, status="success", source="package_buy",
            package_id=pkg["id"])
        db.save_order(tid, ext_no, "energy", "package", address, size,
                      total_usdt, status="success",
                      n6_id=f"package:{pkg['id']}",
                      raw=json.dumps({"package_id": pkg["id"], "size": size}))
        return {"order_id": order_id, "status": "success",
                "pay_method": "balance", "package": pkg, "size": size,
                "total_trx": dec6(total_trx), "total_usdt": dec6(total_usdt),
                "balance_after": dec6(db.balance(tid))}
    if not RECHARGE_TRC20_ADDRESS:
        raise HTTPException(500, "店主未配置 TRC20 收款地址（RECHARGE_TRC20_ADDRESS）")
    expires_at = now + ENERGY_ORDER_TTL_SECONDS
    with db._lock:
        pay_amount = _unique_tail_amount(total_trx,
                                         db.pending_energy_pay_amounts())
        order_id = db.create_energy_order(
            tid, "package", address, total_trx, total_usdt, "trx",
            pay_amount, _ext_no("PKG"), now, expires_at,
            source="package_buy")
        # size/language 存 note，认单发货时读（见 _energy_fulfill package 分支）
        db.DB.execute("UPDATE energy_orders SET note=? WHERE id=?",
                      (json.dumps({"size": size, "language": language}),
                       order_id))
        db.DB.commit()
    return {"order_id": order_id, "status": "pending", "pay_method": "trx",
            "address": address, "size": size, "total_trx": dec6(total_trx),
            "pay_amount": dec6(pay_amount),
            "pay_address": RECHARGE_TRC20_ADDRESS,
            "expires_at": expires_at,
            "expires_in_seconds": ENERGY_ORDER_TTL_SECONDS}


@app.post("/api/energy/packages/{package_id}/{action}")
async def package_action(request: Request, package_id: int, action: str):
    body = await request.json() if request.headers.get(
        "content-type", "").startswith("application/json") else {}
    tid, _, _ = _auth(request, body)
    if action not in ("pause", "resume", "unbind"):
        raise HTTPException(404, "unknown_action")
    pkg = db.get_package(package_id)
    if not pkg or pkg["telegram_id"] != tid:
        raise HTTPException(404, "package_not_found")
    now = int(time.time())
    if action == "pause":
        status = "paused"
    elif action == "unbind":
        status = "unbound"  # 只停补能量，remaining 保留、不退现金
    else:  # resume
        status = "active" if pkg["remaining"] > 0 else "exhausted"
    updated = db.set_package_status(package_id, tid, status, now)
    return {"package": updated}


# ---- 笔数套餐自动补能量轮询 ----
def _trongrid_account_energy(address: str):
    """查地址当前可用能量（EnergyLimit-EnergyUsed，含委托）。
    任何失败返回 None（绝不据此补能量）。"""
    headers = {"TRON-API-KEY": TRONGRID_API_KEY} if TRONGRID_API_KEY else {}
    try:
        r = httpx.post(f"{TRONGRID_BASE}/wallet/getaccountresource",
                       json={"address": address, "visible": True},
                       headers=headers, timeout=20)
        r.raise_for_status()
        data = r.json()
        limit = int(data.get("EnergyLimit") or 0)
        used = int(data.get("EnergyUsed") or 0)
        return max(limit - used, 0)
    except Exception:
        return None


_PACKAGE_NOTIFY = {
    "zh": {
        "refill": "🔁 <b>套餐自动补能量</b>\n已给 <code>{address}</code> 补 1 笔能量，套餐剩余 <b>{remaining}</b> 笔。",
        "exhausted": "🔁 <b>笔数套餐已用完</b>\n<code>{address}</code> 的套餐剩余 0 笔，自动补能量已停止。发 /package 续买。",
    },
    "en": {
        "refill": "🔁 <b>Package auto-refill</b>\n1 transfer of energy added to <code>{address}</code>. Package remaining: <b>{remaining}</b>.",
        "exhausted": "🔁 <b>Package used up</b>\nPackage for <code>{address}</code> has 0 transfers left; auto-refill stopped. Send /package to buy more.",
    },
    "vi": {
        "refill": "🔁 <b>Gói tự động bù năng lượng</b>\nĐã bù 1 lần chuyển cho <code>{address}</code>. Gói còn <b>{remaining}</b> lần.",
        "exhausted": "🔁 <b>Gói đã hết</b>\nGói cho <code>{address}</code> còn 0 lần; đã dừng tự động bù. Gửi /package để mua thêm.",
    },
}


def _notify_user(tid: int, language: str, key: str, **kw):
    """Telegram 通知（优先专用机器人 token）；失败只记日志，绝不影响补能量。"""
    token = TRX_BOT_TOKEN or TELEGRAM_BOT_TOKEN
    if not token or not tid:
        return False
    lang = language if language in _PACKAGE_NOTIFY else "en"
    text = _PACKAGE_NOTIFY[lang][key].format(
        **{k: html.escape(str(v)) for k, v in kw.items()})
    try:
        r = httpx.post(f"https://api.telegram.org/bot{token}/sendMessage",
                       json={"chat_id": tid, "text": text,
                             "parse_mode": "HTML"}, timeout=15)
        return r.status_code == 200
    except Exception as e:
        print(f"[package-poller] notify {tid} failed: {e!r}")
        return False


def _package_poll_once(now: int | None = None):
    """套餐补能量一轮（约 60 秒）：active 且 remaining>0 的绑定地址，
    能量低于一次转账所需、冷却已过、无在途补单、未超每日上限时，
    委托单笔能量并扣 1 笔。查能量失败绝不补。永不抛异常。"""
    now = int(time.time()) if now is None else now
    try:
        if not trxx.configured:
            return
        cooldown = PACKAGE_REFILL_COOLDOWN_MIN * 60
        for pkg in db.active_packages():
            pid, address = pkg["id"], pkg["address"]
            if pkg.get("last_refill_at") and \
                    now - pkg["last_refill_at"] < cooldown:
                continue
            if db.package_inflight(pid):
                continue
            if db.package_refills_since(pid, now - 24 * 3600) >= \
                    PACKAGE_MAX_REFILLS_PER_DAY:
                print(f"[package-poller] package {pid} daily cap reached")
                continue
            energy = _trongrid_account_energy(address)
            if energy is None:
                print(f"[package-poller] package {pid} energy query failed, skip")
                continue
            if energy >= PACKAGE_REFILL_THRESHOLD:
                continue
            if not db.claim_package_refill(pid, now):
                continue
            price_usdt = _energy_price_usdt(PACKAGE_PRICE_TRX,
                                            _trx_usdt_rate())
            order_id = db.create_energy_order(
                pkg["telegram_id"], "transfer", address, PACKAGE_PRICE_TRX,
                price_usdt, "package", None, _ext_no("PKG"), now, now,
                status="processing", source="package", package_id=pid)
            print(f"[package-poller] package {pid} energy={energy} "
                  f"refilling order {order_id}")
            final = _energy_fulfill(db.get_energy_order(order_id))
            if final == "failed_paid":
                db.update_energy_order(order_id, "failed",
                                       note="套餐补能量发货失败，未扣笔数")
                print(f"[package-poller] package {pid} refill FAILED, "
                      "remaining not deducted")
                continue
            updated = db.decrement_package(pid, now)
            remaining = updated["remaining"] if updated else 0
            print(f"[package-poller] package {pid} refilled, "
                  f"remaining={remaining}")
            if remaining <= 0:
                _notify_user(pkg["telegram_id"], pkg.get("language"),
                             "exhausted", address=address)
            else:
                _notify_user(pkg["telegram_id"], pkg.get("language"),
                             "refill", address=address, remaining=remaining)
    except Exception as e:  # 轮询绝不能拖垮主服务
        print(f"[package-poller] error: {e!r}")


# ---------- 地址簿（机器人快速下单）----------
@app.get("/api/address-book")
def address_book_list(request: Request):
    tid, _, _ = _auth(request)
    return {"items": db.list_address_book(tid), "cap": db.ADDRESS_BOOK_CAP}


@app.post("/api/address-book")
async def address_book_add(request: Request):
    body = await request.json()
    tid, username, first = _auth(request, body)
    db.get_user(tid, username, first)
    address = (body.get("address") or "").strip()
    if not valid_tron_address(address):
        raise HTTPException(400, "invalid_address：波场地址无效（T 开头 34 位，校验和不对）")
    label = (body.get("label") or "").strip()
    if label and not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", label):
        raise HTTPException(400, "invalid_label：标签须为 1-16 位字母/数字/_/-")
    result = db.add_address_book(tid, address, label)
    if isinstance(result, str):
        raise HTTPException(409, result)
    return result


@app.delete("/api/address-book/{entry_id}")
def address_book_delete(request: Request, entry_id: int):
    tid, _, _ = _auth(request)
    if not db.delete_address_book(tid, entry_id):
        raise HTTPException(404, "address_book_not_found")
    return {"deleted": entry_id}


def _trx_poller_loop():
    cycle = 0
    while True:
        _trx_poll_once()
        _energy_poll_once()
        _flash_poll_once()
        _flash_exchange_poll_once()
        cycle += 1
        if cycle % 3 == 0:  # 套餐补能量约 60 秒一轮
            _package_poll_once()
        time.sleep(20)


# 直付认单后台线程（TRX_POLLER=0 可关，测试时关掉手动调 _trx_poll_once）
if os.environ.get("TRX_POLLER", "1") != "0":
    threading.Thread(target=_trx_poller_loop, name="trx-poller", daemon=True).start()


# ---------- eSIM 用量 / 续费 ----------
@app.post("/api/esim/usage")
async def esim_usage(request: Request):
    body = await request.json()
    _auth(request, body)
    try:
        return n6.esim_usage(iccid=body.get("iccid", ""), order_id=body.get("order_id", ""))
    except N6Error as e:
        raise HTTPException(e.http_status, f"{e.code}: {e.message}")


@app.post("/api/esim/renewals/options")
async def renewal_options(request: Request):
    body = await request.json()
    _auth(request, body)
    try:
        return _markup_renewal_options(
            n6.renewal_options(order_id=body.get("order_id", ""), iccid=body.get("iccid", "")))
    except N6Error as e:
        raise HTTPException(e.http_status, f"{e.code}: {e.message}")


@app.post("/api/esim/renewals")
async def renewal(request: Request):
    body = await request.json()
    tid, _, _ = _auth(request, body)
    # 续费金额不再信任客户端：服务端重查续费选项，按匹配套餐的 N6 成本价加利润收费；
    # 查不到时（N6 异常）才用客户端金额兜底——前端传的已是加价后的展示价，直接用，不再二次加价。
    payload = body.get("payload") or {}
    cost = _renewal_cost_price(payload)
    if cost is not None:
        amount = sell_price(cost)
    else:
        amount = _money(body.get("amount") or "0")
    ext_no = _ext_no("R")
    new_bal = db.adjust_balance(tid, -amount, "buy_reserve", ref=ext_no, note="eSIM 续费预扣")
    if new_bal is None:
        raise HTTPException(402, "内部余额不足，请先充值（USDT-TRC20）")
    try:
        result = n6.renewal(payload)
    except N6Error as e:
        db.adjust_balance(tid, amount, "buy_refund", ref=ext_no, note=f"续费失败退款：{e.code}")
        raise HTTPException(e.http_status, f"{e.code}: {e.message}")
    status = result.get("status", "processing")
    if status in ("failed", "refunded"):
        db.adjust_balance(tid, amount, "buy_refund", ref=ext_no, note="续费失败退款")
    db.save_order(tid, ext_no, "esim_renew", "", "", None, amount, status=status,
                  n6_id=result.get("order_id", ""), raw=json.dumps(result, ensure_ascii=False))
    return {"external_order_no": ext_no, "status": status, "raw": result}


# ---------- 长期接码 ----------
@app.get("/api/xiaohao/numbers")
def xiaohao_numbers(request: Request):
    _auth(request)
    try:
        return n6.xiaohao_numbers()
    except N6Error as e:
        raise HTTPException(e.http_status, f"{e.code}: {e.message}")


@app.get("/api/xiaohao/sms")
def xiaohao_sms(request: Request, after: str = "0"):
    _auth(request)
    try:
        return n6.xiaohao_sms(after=after)
    except N6Error as e:
        raise HTTPException(e.http_status, f"{e.code}: {e.message}")


# ---------- 店主钱包（管理员）----------
@app.get("/api/admin/n6-balance")
def admin_n6_balance(request: Request):
    _admin(request)
    try:
        return n6.balance()
    except N6Error as e:
        raise HTTPException(e.http_status, f"{e.code}: {e.message}")


@app.get("/api/admin/n6-recharges")
def admin_n6_recharges(request: Request):
    _admin(request)
    try:
        return n6.list_recharges()
    except N6Error as e:
        raise HTTPException(e.http_status, f"{e.code}: {e.message}")


@app.post("/api/admin/n6-recharge")
async def admin_n6_recharge(request: Request):
    body = await request.json()
    _admin(request, body)
    try:
        return n6.create_recharge(body)
    except N6Error as e:
        raise HTTPException(e.http_status, f"{e.code}: {e.message}")


@app.get("/api/admin/pending-recharges")
def admin_pending(request: Request):
    _admin(request)
    rows = db.DB.execute(
        "SELECT * FROM recharges WHERE status='pending' ORDER BY id DESC LIMIT 100").fetchall()
    return {"items": [dict(r) for r in rows]}


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


# 部分系统 mimetypes 缺少 .webp 映射时 StaticFiles 会按 application/octet-stream 返回，先显式注册
mimetypes.add_type("image/webp", ".webp")

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.exception_handler(N6Error)
async def n6_error_handler(_, exc: N6Error):
    return JSONResponse(status_code=exc.http_status,
                        content={"error": {"code": exc.code, "message": exc.message}})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)
