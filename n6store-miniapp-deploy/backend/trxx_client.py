"""TRXX 波场能量租赁 API 客户端（文档 https://develop.trxx.io/zh/ ）。
预充值余额扣费，金额单位 sun（1 TRX = 1,000,000 sun）。
下单：POST /api/v1/frontend/order，请求头 API-KEY / TIMESTAMP（unix 秒）/
SIGNATURE = hex(HMAC-SHA256(secret, f"{timestamp}&{json 键排序紧凑串}"))。
两种下单：普通（energy_amount + period）与单笔笔数（im=1，委托 131,000 能量，
按笔数定价，有效期 1 天，用后回收，只用 65k 退一半费用）。
查单：GET /api/v1/frontend/order/query?serial=...，只需 API-KEY 头；
status: 0 超时关闭 / 10 待付款 / 20 已付款 / 30 委托中 / 31 部分委托 /
32 重试中 / 40 已完成 / 41 退款终止 / 43 异常终止。
receive_address 必须是已激活的波场地址，否则下单失败。
Key/Secret 只从环境变量读，永不写进代码、永不下发前端/机器人。"""
import hashlib
import hmac
import json
import os
import time

import httpx

from .config import TRXX_API_KEY, TRXX_API_SECRET, TRXX_BASE_URL

# 同 n6_client：去掉 NO_PROXY 里带括号的条目，避免 httpx 解析报错
for _k in ("NO_PROXY", "no_proxy"):
    _v = os.environ.get(_k, "")
    if "[" in _v:
        os.environ[_k] = ",".join(p for p in _v.split(",") if "[" not in p)


class TrxxError(Exception):
    def __init__(self, errno: int, message: str = "", extra=None):
        super().__init__(f"trxx errno={errno}: {message}")
        self.errno = errno
        self.message = message
        self.extra = extra or {}


def sign(secret: str, timestamp: str, payload: dict) -> str:
    """SIGNATURE：对 f"{timestamp}&{json_sorted_compact}" 做 HMAC-SHA256 hex。"""
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hmac.new(secret.encode(), f"{timestamp}&{body}".encode(),
                    hashlib.sha256).hexdigest()


class TrxxClient:
    def __init__(self, api_key: str = "", api_secret: str = "", base_url: str = ""):
        self.api_key = api_key or TRXX_API_KEY
        self.api_secret = api_secret or TRXX_API_SECRET
        self.base_url = (base_url or TRXX_BASE_URL).rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def _require_configured(self):
        if not self.configured:
            raise TrxxError(-1, "energy_not_configured：TRXX_API_KEY/SECRET 未配置")

    def create_order(self, payload: dict) -> dict:
        """签名下单。errno==0 返回 {serial, amount(sun), balance(sun)}；
        errno>0 或网络错误抛 TrxxError。"""
        self._require_configured()
        timestamp = str(int(time.time()))
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        headers = {
            "API-KEY": self.api_key,
            "TIMESTAMP": timestamp,
            "SIGNATURE": sign(self.api_secret, timestamp, payload),
            "Content-Type": "application/json",
        }
        try:
            r = httpx.post(f"{self.base_url}/api/v1/frontend/order",
                           content=body, headers=headers, timeout=30.0)
        except httpx.RequestError as e:
            raise TrxxError(-2, f"网络错误: {e}")
        try:
            data = r.json()
        except Exception:
            raise TrxxError(-3, f"TRXX 返回非 JSON（HTTP {r.status_code}）: {r.text[:200]}")
        if data.get("errno") != 0:
            raise TrxxError(int(data.get("errno") or -3),
                            str(data.get("message") or r.text[:200]), data)
        return data

    def create_per_transfer(self, receive_address: str, out_trade_no: str = "",
                            period: str = "1D") -> dict:
        """单笔笔数下单：委托 131,000 能量够转 1 次 USDT（对方无 U 也够），
        有效期 1 天，用后回收，只用 65k 退一半。"""
        payload = {"im": 1, "period": period, "receive_address": receive_address}
        if out_trade_no:
            payload["out_trade_no"] = out_trade_no
        return self.create_order(payload)

    def create_energy(self, energy_amount: int, period: str,
                      receive_address: str, out_trade_no: str = "") -> dict:
        """普通下单：按能量数量 + 租期（15MIN/1H/1D/3D/30D）。"""
        payload = {"energy_amount": int(energy_amount), "period": period,
                   "receive_address": receive_address}
        if out_trade_no:
            payload["out_trade_no"] = out_trade_no
        return self.create_order(payload)

    def query_order(self, serial: str) -> dict:
        """查单（只需 API-KEY 头）。返回含 status/refund_amount/details。"""
        self._require_configured()
        try:
            r = httpx.get(f"{self.base_url}/api/v1/frontend/order/query",
                          params={"serial": serial},
                          headers={"API-KEY": self.api_key}, timeout=30.0)
        except httpx.RequestError as e:
            raise TrxxError(-2, f"网络错误: {e}")
        try:
            data = r.json()
        except Exception:
            raise TrxxError(-3, f"TRXX 返回非 JSON（HTTP {r.status_code}）: {r.text[:200]}")
        if data.get("errno") not in (0, None):
            raise TrxxError(int(data.get("errno") or -3),
                            str(data.get("message") or r.text[:200]), data)
        return data
