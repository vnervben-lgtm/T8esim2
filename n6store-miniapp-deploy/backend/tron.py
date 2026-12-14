"""波场（TRON）地址校验：正则 + base58check 校验和，纯标准库实现，无新依赖。
地址格式：'T' 开头共 34 字符，base58 解码后 25 字节 =
0x41 前缀(1) + 地址哈希(20) + 校验和(4，double-SHA256 前 4 字节)。"""
import hashlib
import re

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(_B58_ALPHABET)}
_ADDR_RE = re.compile(r"^T[1-9A-HJ-NP-Za-km-z]{33}$")


def _b58decode(s: str) -> bytes | None:
    n = 0
    for c in s:
        v = _B58_INDEX.get(c)
        if v is None:
            return None
        n = n * 58 + v
    # 前导 '1' 对应前导零字节
    pad = len(s) - len(s.lstrip("1"))
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\x00" * pad + body


def _b58encode(raw: bytes) -> str:
    pad = len(raw) - len(raw.lstrip(b"\x00"))
    n = int.from_bytes(raw, "big") if raw else 0
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58_ALPHABET[r] + out
    return "1" * pad + out


def hex_to_base58_address(value: str) -> str | None:
    """TronGrid 原生交易里的地址常为 hex（41 + 20 字节哈希），转 base58check。
    已是合法 base58 地址则原样返回；无法解析返回 None。"""
    if not isinstance(value, str) or not value:
        return None
    if valid_tron_address(value):
        return value
    try:
        payload = bytes.fromhex(value)
    except ValueError:
        return None
    if len(payload) != 21 or payload[0] != 0x41:
        return None
    checksum = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    return _b58encode(payload + checksum)


def valid_tron_address(address: str) -> bool:
    if not isinstance(address, str) or not _ADDR_RE.match(address):
        return False
    raw = _b58decode(address)
    if raw is None or len(raw) != 25 or raw[0] != 0x41:
        return False
    payload, checksum = raw[:21], raw[21:]
    digest = hashlib.sha256(hashlib.sha256(payload).digest()).digest()
    return digest[:4] == checksum
