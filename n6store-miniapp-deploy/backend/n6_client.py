"""N6Store API v1 客户端（文档 https://ttrx.io/api-docs ，v1.08）。
约定：JSON；金额为 USDT 十进制字符串（6 位小数），永不用 float；时间为 ISO-8601 UTC。
鉴权：Authorization: Bearer <N6_API_KEY>（或 X-API-Key）。
错误按 code 分支，不依赖 message 文案。429 按 Retry-After 等待；503 try_again 用同一单号原样重试一次。
"""
import os
import time
from decimal import Decimal

import httpx

from .config import N6_API_KEY, N6_BASE_URL

# 沙箱/代理环境里的 NO_PROXY 常含 "[::1]"、"[fd8b:...]" 这类带括号的条目，
# httpx 解析它会报 InvalidURL（Invalid port: ':1]'）。去掉带括号的条目即可；
# 保留 trust_env（代理 + SSL_CERT_FILE 证书）才能正常走出口代理访问外网。
for _k in ("NO_PROXY", "no_proxy"):
    _v = os.environ.get(_k, "")
    if "[" in _v:
        os.environ[_k] = ",".join(p for p in _v.split(",") if "[" not in p)


class N6Error(Exception):
    def __init__(self, http_status: int, code: str, message: str = "", extra=None):
        super().__init__(f"{http_status} {code}: {message}")
        self.http_status = http_status
        self.code = code
        self.message = message
        self.extra = extra or {}


def dec6(value) -> str:
    return str(Decimal(str(value)).quantize(Decimal("0.000001")))


class N6Client:
    def __init__(self, api_key: str = "", base_url: str = ""):
        self.api_key = api_key or N6_API_KEY
        self.base_url = (base_url or N6_BASE_URL).rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _headers(self, auth: bool) -> dict:
        h = {"Content-Type": "application/json"}
        if auth:
            if not self.api_key:
                raise N6Error(401, "missing_api_key", "N6_API_KEY 未配置")
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def request(self, method: str, path: str, auth: bool = False, **kw):
        """同步请求；429 等一个 Retry-After 后重试一次；503 try_again 调用方用同一单号重试。"""
        url = f"{self.base_url}{path}"
        for attempt in range(2):
            try:
                r = httpx.request(method, url, headers=self._headers(auth),
                                  timeout=30.0, **kw)
            except httpx.RequestError as e:
                raise N6Error(502, "provider_unavailable", f"网络错误: {e}")
            if r.status_code == 429 and attempt == 0:
                time.sleep(int(r.headers.get("Retry-After", "2") or 2))
                continue
            if r.status_code >= 400:
                try:
                    err = r.json().get("error", {})
                except Exception:
                    err = {}
                raise N6Error(r.status_code, err.get("code", "bad_request"),
                              err.get("message", r.text[:300]), err)
            return r.json() if r.content else {}
        raise N6Error(429, "rate_limited", "请求过快，请稍后重试")

    # ---- 公开接口（无需 Key）----
    def whoami(self):
        return self.request("GET", "/api/v1/whoami", auth=True)

    def ip(self):
        return self.request("GET", "/api/v1/ip", auth=False)

    def products(self, with_group: bool = False):
        return self.request("GET", "/api/v1/products" + ("?with=group" if with_group else ""))

    def gas_catalog(self):
        return self.request("GET", "/api/v1/gas/catalog")

    def xiaohao_catalog(self):
        return self.request("GET", "/api/v1/xiaohao/catalog")

    # ---- 下单与订单 ----
    def create_order(self, payload: dict):
        return self.request("POST", "/api/v1/orders", auth=True, json=payload)

    def get_order(self, order_id: str, sync: bool = False):
        return self.request("GET", f"/api/v1/orders/{order_id}" + ("?sync=true" if sync else ""),
                            auth=True)

    def get_order_by_external(self, external_no: str):
        return self.request("GET", f"/api/v1/orders/by-external/{external_no}", auth=True)

    def list_orders(self, limit: int = 50, offset: int = 0):
        return self.request("GET", f"/api/v1/orders?limit={limit}&offset={offset}", auth=True)

    def balance(self):
        return self.request("GET", "/api/v1/balance", auth=True)

    # ---- eSIM ----
    def esim_usage_by_order(self, order_id: str):
        return self.request("GET", f"/api/v1/orders/{order_id}/usage")

    def esim_usage(self, iccid: str = "", order_id: str = ""):
        body = {}
        if iccid:
            body["iccid"] = iccid
        if order_id:
            body["order_id"] = order_id
        return self.request("POST", "/api/v1/usage", json=body)

    def renewal_options(self, order_id: str = "", iccid: str = ""):
        body = {}
        if order_id:
            body["order_id"] = order_id
        if iccid:
            body["iccid"] = iccid
        return self.request("POST", "/api/v1/renewals/options", auth=True, json=body)

    def renewal(self, payload: dict):
        return self.request("POST", "/api/v1/renewals", auth=True, json=payload)

    # ---- 链上手续费 gas ----
    def gas_quote(self, chain: str, address: str, package_id: str = "", coin_amount: str = ""):
        body = {"chain": chain, "address": address}
        if package_id:
            body["package_id"] = package_id
        if coin_amount:
            body["coin_amount"] = coin_amount
        return self.request("POST", "/api/v1/gas/quote", auth=True, json=body)

    # ---- 长期接码 xiaohao ----
    def xiaohao_numbers(self):
        return self.request("GET", "/api/v1/xiaohao/numbers", auth=True)

    def xiaohao_sms(self, after: str = ""):
        return self.request("GET", "/api/v1/xiaohao/sms" + (f"?after={after}" if after else ""),
                            auth=True)

    # ---- 自动充值（店主钱包）----
    def create_recharge(self, payload: dict):
        return self.request("POST", "/api/v1/recharges", auth=True, json=payload)

    def get_recharge(self, recharge_id: str, sync: bool = False):
        return self.request("GET", f"/api/v1/recharges/{recharge_id}" + ("?sync=true" if sync else ""),
                            auth=True)

    def list_recharges(self):
        return self.request("GET", "/api/v1/recharges", auth=True)
