"""Telegram Mini App initData 校验（Telegram 官方算法）。
secret = SHA256(bot_token)；data_check_string = 除 hash 外按 key 排序的 key=value 换行拼接；
HMAC-SHA256(secret, data_check_string) 与 hash 比对。auth_date 超过 24h 视为过期。
本地调试：ALLOW_DEV_AUTH=1 时允许 X-Dev-Telegram-Id 请求头（生产必须关闭）。
机器人内部调用：X-Internal-Token 与 INTERNAL_TOKEN 比对。
"""
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

from .config import ALLOW_DEV_AUTH, INTERNAL_TOKEN, TELEGRAM_BOT_TOKEN


def validate_init_data(init_data: str):
    if not init_data:
        return None
    if not TELEGRAM_BOT_TOKEN:
        return None
    pairs = dict(parse_qsl(init_data))
    recv_hash = pairs.pop("hash", "")
    if not recv_hash:
        return None
    check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hashlib.sha256(TELEGRAM_BOT_TOKEN.encode()).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, recv_hash):
        return None
    try:
        if int(pairs.get("auth_date", "0")) < time.time() - 86400:
            return None
        user = json.loads(pairs.get("user", "{}"))
    except Exception:
        return None
    return user


def get_user_from_request(headers, init_data: str = ""):
    """返回 (telegram_id, username, first_name) 或 None。"""
    # 1) 机器人内部调用
    if INTERNAL_TOKEN and headers.get("x-internal-token") == INTERNAL_TOKEN:
        tid = headers.get("x-telegram-id")
        if tid and tid.isdigit():
            return int(tid), headers.get("x-telegram-username", ""), ""
    # 2) Mini App initData（Header 或 body 字段）
    user = validate_init_data(init_data or headers.get("x-telegram-init-data", ""))
    if user and user.get("id"):
        return int(user["id"]), user.get("username", ""), user.get("first_name", "")
    # 3) 本地调试
    if ALLOW_DEV_AUTH:
        tid = headers.get("x-dev-telegram-id")
        if tid and tid.isdigit():
            return int(tid), "dev_user", "Dev"
    return None
