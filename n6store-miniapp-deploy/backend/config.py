"""配置：只读环境变量，Key 永不写进代码。"""
import os
from decimal import Decimal, InvalidOperation


def _markup_pct(name: str = "MARKUP_PCT", default: str = "30") -> Decimal:
    try:
        v = Decimal(str(os.environ.get(name, default) or default))
    except InvalidOperation:
        return Decimal(default)
    return v if v >= 0 else Decimal(default)


def _decimal_env(name: str, default: str) -> Decimal:
    try:
        v = Decimal(str(os.environ.get(name, default) or default))
    except InvalidOperation:
        return Decimal(default)
    return v if v > 0 else Decimal(default)


def _load_dotenv(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


_load_dotenv()
_load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


N6_API_KEY = env("N6_API_KEY")
N6_BASE_URL = env("N6_BASE_URL", "https://ttrx.io").rstrip("/")
TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
BOT_USERNAME = env("BOT_USERNAME")
# 独立 TRX/能量专用机器人（@BotFather 另建一个机器人后填入，见 backend/bot_trx.py）：
# 留空 = 不启动第二个机器人；填入后 start.sh 会在同容器里多起一个进程，
# 只做 /trx 买币 + /energy 租能量（无商店 Mini App），后端/余额/订单与商店机器人共用。
TRX_BOT_TOKEN = env("TRX_BOT_TOKEN", "")
MINI_APP_URL = env("MINI_APP_URL", "https://example.com/")
INTERNAL_TOKEN = env("INTERNAL_TOKEN", "change-me-to-a-random-string")
# 用户充值：USDT-TRC20 收款地址（店主钱包地址，占位符，真实地址填入 .env；绝不写进代码）
RECHARGE_TRC20_ADDRESS = env("RECHARGE_TRC20_ADDRESS", "")
# 可选：链上自动核对充值（Tronscan/TronGrid），v1 为人工确认流程，此 Key 留空即不启用
TRONGRID_API_KEY = env("TRONGRID_API_KEY", "")
ADMIN_IDS = {int(x) for x in env("ADMIN_TELEGRAM_IDS").split(",") if x.strip().isdigit()}
ALLOW_DEV_AUTH = env("ALLOW_DEV_AUTH", "0") == "1"
DATABASE_URL = env("DATABASE_URL", "sqlite:///./n6store.db")
PORT = int(env("PORT", "8000") or 8000)
# 利润率（%）：售价 = N6 成本 x (1 + MARKUP_PCT/100)，默认 30；改 .env / Railway 变量即生效
MARKUP_PCT = _markup_pct()
# TRX 币单独利润率（%）：机器人卖 TRX（N6 gas tron）用，默认 10，不走全店 30%
# （TRX 是明码标价的币，30% 加价没人买；靠小额便利费走量）
TRX_MARKUP_PCT = _markup_pct("TRX_MARKUP_PCT", "10")

# 波场能量租赁供货商 TRXX（trxx.io，文档 develop.trxx.io）：预充值余额扣费，
# API Key/Secret 在 trxx.io 用户中心申请。任一留空 = 能量功能未启用
# （/api/energy/* 返回 503 energy_not_configured，机器人显示即将上线）。
TRXX_API_KEY = env("TRXX_API_KEY", "")
TRXX_API_SECRET = env("TRXX_API_SECRET", "")
TRXX_BASE_URL = env("TRXX_BASE_URL", "https://trxx.io").rstrip("/")
# 能量零售价（TRX 计价）：单笔笔数 1 次 / 65,000 能量 1 小时 / 131,000 能量 1 小时
ENERGY_PRICE_TRANSFER_TRX = _decimal_env("ENERGY_PRICE_TRANSFER_TRX", "2.5")
ENERGY_PRICE_65K_TRX = _decimal_env("ENERGY_PRICE_65K_TRX", "2.5")
ENERGY_PRICE_131K_TRX = _decimal_env("ENERGY_PRICE_131K_TRX", "4.5")

# 能量闪租（竞品同款）：客户不用点按钮，把精确金额 TRX 转到收款地址
# （RECHARGE_TRC20_ADDRESS），后台轮询 TronGrid 按金额档位认单，
# 自动给付款钱包委托能量。FLASH_RENT_ENABLED=0 关闭（默认开；
# 还需 TRXX 已配置且收款地址已设置才真正生效）。
FLASH_RENT_ENABLED = env("FLASH_RENT_ENABLED", "1") != "0"
# 档位金额（TRX，须精确相等才认单）：档 1 = 单笔笔数（im=1），档 2 = 131,000/1 小时
FLASH_TIER1_TRX = _decimal_env("FLASH_TIER1_TRX", "2.5")
FLASH_TIER2_TRX = _decimal_env("FLASH_TIER2_TRX", "4.5")

# 笔数套餐（竞品同款）：绑定地址，机器人定期查钱包能量，不足自动补单笔能量。
# 每笔价格（TRX），套餐档位 10/50/100 笔；补能量冷却与每日上限为防滥用/防失控护栏。
PACKAGE_PRICE_TRX = _decimal_env("PACKAGE_PRICE_TRX", "1.8")


def _int_env(name: str, default: int) -> int:
    try:
        v = int(str(os.environ.get(name, default) or default))
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


PACKAGE_REFILL_COOLDOWN_MIN = _int_env("PACKAGE_REFILL_COOLDOWN_MIN", 10)
PACKAGE_MAX_REFILLS_PER_DAY = _int_env("PACKAGE_MAX_REFILLS_PER_DAY", 50)


def _fee_pct(name: str, default: str) -> Decimal:
    v = _markup_pct(name, default)
    return v if v < 100 else Decimal(default)


# 闪兑 USDT->TRX（竞品同款）：客户把 USDT-TRC20 转到专用闪兑地址，后台轮询
# TronGrid 认单，按实时汇率扣手续费后经 N6 gas 把 TRX 自动打回转出地址。
# FLASH_EXCHANGE_ADDRESS 必须用专用钱包（不要与 RECHARGE_TRC20_ADDRESS 共用，
# 否则充值/直付/闪兑三路认单互相干扰）；留空 = 闪兑未启用（机器人显示即将上线）。
# 手续费默认 8%：N6 gas 成本含 4% 手续费（成本=币量*汇率*1.04），
# 闪兑发币量=USDT/汇率*(1-费率)，费率须明显高于 4% 才有利润，勿调到 4% 以下。
FLASH_EXCHANGE_ADDRESS = env("FLASH_EXCHANGE_ADDRESS", "")
FLASH_EXCHANGE_FEE_PCT = _fee_pct("FLASH_EXCHANGE_FEE_PCT", "8")
FLASH_EXCHANGE_MIN_USDT = _decimal_env("FLASH_EXCHANGE_MIN_USDT", "10")
FLASH_EXCHANGE_MAX_USDT = _decimal_env("FLASH_EXCHANGE_MAX_USDT", "5000")
