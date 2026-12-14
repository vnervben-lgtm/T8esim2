"""Telegram 机器人：/start 带 Mini App 按钮，/balance /orders /help，/trx 买 TRX 币，
/energy 租波场能量。机器人不直接调 N6Store/TRXX，统一走本后端
（INTERNAL_TOKEN 内部鉴权），Key 只留在后端。
/trx 流程：选套餐（10/20/50/100/自定义 1-1600）-> 收币地址 -> 报价 ->
选付款（内部余额 / USDT-TRC20 直付）-> 确认。直付按唯一金额认单，后端轮询发货，
机器人每 15 秒查单并通知结果。文案按用户语言 zh/en/vi 自动切换。
/energy 流程：选套餐（单笔笔数/65k/131k）-> 接收地址 -> 选付款（内部余额 /
TRX 直付）-> 确认。TRXX 未配置时后端返回 503，机器人显示即将上线。
两种模式共用本模块（build_application(token, mode)）：
- mode="store"：商店机器人 @T8esim_bot（Mini App + /trx + /energy），本文件 main()。
- mode="trx"：独立 TRX/能量专用机器人（无商店 Mini App），入口 backend/bot_trx.py，
  需在 @BotFather 另建机器人并配置 TRX_BOT_TOKEN；后端/余额/订单与商店机器人共用。
运行：.venv/bin/python -m backend.bot  （需先配好 .env：TELEGRAM_BOT_TOKEN / MINI_APP_URL / INTERNAL_TOKEN）
"""
import asyncio
import html
import os
from decimal import Decimal, InvalidOperation

import httpx
from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup,
                      Update, WebAppInfo)
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, ConversationHandler, Defaults,
                          MessageHandler, filters)

from .config import BOT_USERNAME, INTERNAL_TOKEN, MINI_APP_URL, TELEGRAM_BOT_TOKEN
from .tron import valid_tron_address

# 沙箱/代理环境里的 NO_PROXY 常含 "[::1]" 这类带括号的条目，httpx 解析会报
# InvalidURL（Invalid port: ':1]'），PTB 构建 httpx 客户端时就会崩。
# 与 n6_client.py 相同处理：去掉带括号的条目，保留代理出口。
for _k in ("NO_PROXY", "no_proxy"):
    _v = os.environ.get(_k, "")
    if "[" in _v:
        os.environ[_k] = ",".join(p for p in _v.split(",") if "[" not in p)

BACKEND = os.environ.get("BACKEND_URL", "http://127.0.0.1:8000")

# /trx 对话状态
PKG, CUSTOM, ADDRESS, PAY, CONFIRM = range(5)
TRX_PACKAGES = (10, 20, 50, 100)
# /energy 对话状态
E_PKG, E_ADDRESS, E_PAY, E_CONFIRM = range(4)
ENERGY_PRODUCTS = ("transfer", "65k", "131k")

I18N = {
    "zh": {
        "welcome": "🛍️ <b>欢迎来到 N6Store 商店！</b>\n━━━━━━━━━━━━━━\n先在 Mini App 里用 USDT-TRC20 充值内部余额，再购买 Telegram Premium / Stars、eSIM、链上手续费和长期接码号码。\n\n🪙 点「购买 TRX」买 TRX 币\n🔋 点「租能量」租波场能量（转 USDT 更省）\n余额付款或直付都可以。\n━━━━━━━━━━━━━━\n命令：/trx 买 TRX · /energy 租能量 · /balance 余额 · /orders 订单 · /help 帮助\n🆘 客服：@eli881125",
        "open_shop": "🛍️ 打开商店 Mini App",
        "buy_trx": "🪙 购买 TRX",
        "rent_energy": "🔋 租能量",
        "choose_package": "🪙 <b>购买 TRX</b>（第 1/3 步）\n━━━━━━━━━━━━━━\n选择要购买的 TRX 数量 👇\n💡 价格按实时行情，确认页显示最终报价。",
        "custom": "✏️ 自定义数量",
        "custom_prompt": "✏️ <b>自定义数量</b>（第 1/3 步）\n请输入 TRX 数量（1-1600）：",
        "invalid_amount": "⚠️ 数量无效，请输入 1-1600 之间的数字：",
        "enter_address": "📥 <b>接收地址</b>（第 2/3 步）\n━━━━━━━━━━━━━━\n请输入接收 TRX 的波场地址（T 开头，34 位）：\n例：<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n⚠️ 请仔细核对，地址填错币会丢失，无法找回！",
        "invalid_address": "⚠️ 地址无效（校验和不对），请重新输入波场地址：\n例：<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>",
        "quote": "🧾 <b>订单报价</b>（第 3/3 步）\n━━━━━━━━━━━━━━\n🪙 购买：<b>{amount} TRX</b>\n💵 价格：<b>{price} USDT</b>\n📥 接收地址：\n<code>{address}</code>\n━━━━━━━━━━━━━━\n请选择付款方式 👇",
        "pay_balance": "💰 内部余额付款",
        "pay_usdt": "💵 USDT-TRC20 直付",
        "cancel": "❌ 取消",
        "cancelled": "❌ 已取消。发 /start 回主菜单。",
        "confirm": "✅ <b>请确认订单</b>\n━━━━━━━━━━━━━━\n🪙 购买：<b>{amount} TRX</b>\n💵 价格：<b>{price} USDT</b>\n📥 接收地址：\n<code>{address}</code>\n💳 付款方式：<b>{method}</b>\n━━━━━━━━━━━━━━\n⚠️ 确认前请核对地址，填错无法找回。",
        "confirm_btn": "✅ 确认下单",
        "back_btn": "⬅️ 返回",
        "method_balance": "内部余额",
        "method_usdt": "USDT-TRC20 直付",
        "quote_failed": "⚠️ 报价失败：{error}\n请稍后再试 /trx，或联系客服 @eli881125。",
        "order_failed": "⚠️ 下单失败：{error}\n请稍后再试，或联系客服 @eli881125。",
        "balance_success": "✅ <b>购买成功！</b>\n━━━━━━━━━━━━━━\n🪙 <b>{amount} TRX</b> 正在发送到：\n<code>{address}</code>\n💵 实付：<b>{price} USDT</b>，内部余额剩余：<b>{balance} USDT</b>",
        "balance_processing": "⏳ <b>订单处理中</b>\n━━━━━━━━━━━━━━\n🪙 <b>{amount} TRX</b> 将发送到：\n<code>{address}</code>\n💵 实付：<b>{price} USDT</b>，内部余额剩余：<b>{balance} USDT</b>\n稍后用 /orders 查看状态。",
        "balance_failed": "❌ <b>下单失败</b>\n款项已退回内部余额（剩余 <b>{balance} USDT</b>）。\n请稍后再试 /trx，或联系客服 @eli881125。",
        "insufficient": "⚠️ <b>内部余额不足</b>（需 <b>{price} USDT</b>）\n请先在 Mini App「充值」页用 USDT-TRC20 充值，或改用 USDT 直付重新下单 /trx。",
        "usdt_instructions": "💵 <b>USDT-TRC20 直付</b>\n━━━━━━━━━━━━━━\n⏰ 请在 <b>30 分钟</b>内转账，超时订单失效。\n\n📥 收款地址（点按复制）：\n<code>{pay_address}</code>\n\n💰 转账金额（点按复制，必须一分不差）：\n<code>{pay_amount}</code> USDT\n━━━━━━━━━━━━━━\n⚠️ 金额必须与上面<b>完全一致</b>（含全部小数），系统靠金额认单；金额不对无法自动发货。\n✅ 到账后自动发货，<b>{amount} TRX</b> 将发送到：\n<code>{address}</code>\n我会在这里通知你，请勿重复转账。",
        "usdt_received": "✅ <b>已收到付款</b>，正在发送 TRX，请稍候…",
        "usdt_success": "✅ <b>购买成功！</b>\n━━━━━━━━━━━━━━\n🪙 <b>{amount} TRX</b> 已发送到：\n<code>{address}</code>\n感谢使用！再买发 /trx，租能量发 /energy。",
        "usdt_failed_paid": "⚠️ <b>发货失败</b>\n已收到你的付款，但发货失败。款项不会丢失，请联系客服 @eli881125 处理退款（订单号 <code>{order_id}</code>）。",
        "usdt_expired": "⌛ <b>订单已过期</b>（30 分钟未收到付款）\n如需购买请重新 /trx，<b>不要</b>再向旧订单金额转账。\n已转账但未到账？联系客服 @eli881125。",
        "usdt_timeout": "⏳ 订单仍在处理中，请稍后用 /orders 查看，或联系客服 @eli881125（订单号 <code>{order_id}</code>）。",
        "energy_intro": "🔋 <b>租波场能量</b>（第 1/3 步）\n━━━━━━━━━━━━━━\n转 USDT-TRC20 别直接烧 TRX（约 <b>6.5 TRX/次</b>），租能量只要 <b>2.5 TRX</b> 起，省 60% 以上！\n\n📌 对方已有 USDT → <b>65,000</b> 就够\n📌 对方没有 USDT → 需要 <b>131,000</b>\n⚠️ 能量租到<b>你自己的发送钱包</b>，不是对方钱包。\n━━━━━━━━━━━━━━\n选择套餐 👇\n一点 TRX 都没有？先 /trx 买一点，再回来租能量。",
        "energy_name_transfer": "⚡️ 1 次转账",
        "energy_name_65k": "🔋 65,000 能量/1小时",
        "energy_name_131k": "🔋 131,000 能量/1小时",
        "energy_coming_soon": "🔋 <b>能量租赁即将上线</b>，敬请期待！\n先用 /trx 买 TRX 也可以转 USDT。\n🆘 客服：@eli881125",
        "energy_enter_address": "📥 <b>接收能量的地址</b>（第 2/3 步）\n━━━━━━━━━━━━━━\n请输入<b>你自己发送 USDT 的钱包</b>地址（T 开头，34 位，须已激活）：\n例：<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n⚠️ 能量是租到发送方钱包的，填对方地址没用！请仔细核对。",
        "energy_quote": "🧾 <b>订单报价</b>（第 3/3 步）\n━━━━━━━━━━━━━━\n🔋 套餐：<b>{product}</b>\n💵 价格：<b>{price_trx} TRX</b>{price_usdt_part}\n📥 接收地址：\n<code>{address}</code>\n━━━━━━━━━━━━━━\n请选择付款方式 👇",
        "energy_usdt_part": " ≈ {price_usdt} USDT",
        "energy_pay_balance": "💰 内部余额（{price_usdt} USDT）",
        "energy_pay_trx": "⚡ TRX 直付（{price_trx} TRX）",
        "energy_confirm": "✅ <b>请确认订单</b>\n━━━━━━━━━━━━━━\n🔋 套餐：<b>{product}</b>\n💵 价格：<b>{price}</b>\n📥 接收地址：\n<code>{address}</code>\n💳 付款方式：<b>{method}</b>\n━━━━━━━━━━━━━━\n⚠️ 请核对地址：能量租到发送方钱包。",
        "energy_method_balance": "内部余额",
        "energy_method_trx": "TRX 直付",
        "energy_balance_success": "✅ <b>能量已到账！</b>\n━━━━━━━━━━━━━━\n🔋 能量已委托到：\n<code>{address}</code>\n现在可以转 USDT 了，请在有效期内使用。\n💵 实付：<b>{price_usdt} USDT</b>，内部余额剩余：<b>{balance} USDT</b>",
        "energy_balance_processing": "⏳ <b>能量委托中</b>\n━━━━━━━━━━━━━━\n稍后到账：\n<code>{address}</code>\n💵 实付：<b>{price_usdt} USDT</b>，内部余额剩余：<b>{balance} USDT</b>\n稍后用 /orders 查看状态。",
        "energy_balance_failed": "❌ <b>发货失败</b>\n款项已退回内部余额（剩余 <b>{balance} USDT</b>）。\n请稍后再试 /energy，或联系客服 @eli881125。",
        "energy_insufficient": "⚠️ <b>内部余额不足</b>（需 <b>{price_usdt} USDT</b>）\n请先在 Mini App「充值」页用 USDT-TRC20 充值，或改用 TRX 直付重新下单 /energy。",
        "energy_rate_unavailable": "⚠️ 暂时无法用内部余额付款（汇率不可用），请改用 TRX 直付重新下单 /energy。",
        "energy_trx_instructions": "⚡ <b>TRX 直付</b>\n━━━━━━━━━━━━━━\n⏰ 请在 <b>30 分钟</b>内转账，超时订单失效。\n\n📥 收款地址（点按复制）：\n<code>{pay_address}</code>\n\n💰 转账金额（点按复制，必须一分不差）：\n<code>{pay_amount}</code> TRX\n━━━━━━━━━━━━━━\n⚠️ 金额必须与上面<b>完全一致</b>（含全部小数），系统靠金额认单；金额不对无法自动发货。\n✅ 到账后能量将自动委托到：\n<code>{address}</code>\n我会在这里通知你，请勿重复转账。",
        "energy_received": "✅ <b>已收到付款</b>，正在委托能量，请稍候…",
        "energy_success": "✅ <b>能量已到账！</b>\n━━━━━━━━━━━━━━\n🔋 能量已委托到：\n<code>{address}</code>\n现在可以转 USDT 了，请在有效期内使用（1 小时套餐 1 小时内，单笔套餐当天内）。",
        "energy_failed_paid": "⚠️ <b>发货失败</b>\n已收到你的付款，但发货失败。款项不会丢失，请联系客服 @eli881125 处理退款（订单号 <code>{order_id}</code>）。",
        "energy_expired": "⌛ <b>订单已过期</b>（30 分钟未收到付款）\n如需租能量请重新 /energy，<b>不要</b>再向旧订单金额转账。\n已转账但未到账？联系客服 @eli881125。",
        "energy_timeout": "⏳ 订单仍在处理中，请稍后用 /orders 查看，或联系客服 @eli881125（订单号 <code>{order_id}</code>）。",
        "help": "❓ <b>帮助</b>\n━━━━━━━━━━━━━━\n/start 打开商店\n/trx 购买 TRX 币\n/energy 租波场能量\n/balance 查内部余额\n/orders 查最近订单\n/help 帮助\n━━━━━━━━━━━━━━\n💰 充值：USDT-TRC20 转到 Mini App 显示的地址，提交金额+交易哈希，等管理员确认。\n🆘 客服：@eli881125",
        # 独立 TRX/能量专用机器人（mode="trx"）文案
        "welcome_trx": "⚡️ <b>TRX Energy — 租波场能量更便宜</b>\n转 USDT-TRC20 更省，别再烧 TRX！\n\n💸 直接烧 TRX：约 6.5 TRX/次\n🔋 在这里租能量：只要 <b>2.5 TRX</b> 起 — 省 60% 以上！\n━━━━━━━━━━━━━━\n🔋 <b>能量价格表</b>\n• 单笔转账（自动给 131,000，用得少退一部分）：<b>2.5 TRX</b>\n• 65,000 能量 / 1 小时：<b>2.5 TRX</b>\n• 131,000 能量 / 1 小时：<b>4.5 TRX</b>\n📌 对方已有 USDT → 65,000 就够\n📌 对方没有 USDT → 需要 131,000\n━━━━━━━━━━━━━━\n🪙 <b>买 TRX</b>：付 USDT-TRC20，自动发 TRX，价格按实时行情。\n✅ 24/7 自动发货，能量几秒到账\n✅ 无需 KYC、不连钱包、绝不索要助记词\n✅ TRX/USDT 直付，不用先充值\n👇 选择下面的服务\n🆘 客服：@eli881125",
        "help_trx": "❓ <b>常见问题</b>\n━━━━━━━━━━━━━━\n<b>转一次 USDT 需要多少能量？</b>\n对方已有 USDT：65,000 就够。对方没有 USDT：需要 131,000。不确定就选「单笔转账」，自动给 131,000。\n\n<b>能量租到哪个钱包？</b>\n租到你自己发送 USDT 的钱包，不是对方的。填地址时填发送方地址。\n\n<b>能量多久有效？</b>\n1 小时套餐：1 小时内用。单笔转账套餐：当天内有效，用掉后回收。\n\n<b>怎么付款？</b>\n租能量可 TRX 直付或内部余额；买 TRX 可 USDT-TRC20 直付或内部余额。直付请按含全部小数的精确金额在 30 分钟内转账，系统靠金额认单、自动发货。\n\n<b>一点 TRX 都没有怎么办？</b>\n先点「购买 TRX」用 USDT 买一点 TRX，再回来租能量。\n━━━━━━━━━━━━━━\n/start 主菜单 · /trx 买 TRX · /energy 租能量\n/balance 余额 · /orders 订单\n🆘 客服：@eli881125",
        "btn_balance": "💰 余额",
        "btn_orders": "🧾 订单",
        "btn_help": "❓ 帮助",
        "insufficient_trx": "⚠️ <b>内部余额不足</b>（需 <b>{price} USDT</b>）\n请改用 USDT-TRC20 直付重新下单 /trx，或联系客服 @eli881125 充值余额。",
        "energy_insufficient_trx": "⚠️ <b>内部余额不足</b>（需 <b>{price_usdt} USDT</b>）\n请改用 TRX 直付重新下单 /energy，或联系客服 @eli881125 充值余额。",
        "balance_info_trx": "💰 <b>内部余额：{balance} USDT</b>\n━━━━━━━━━━━━━━\n内部余额是可选付款方式：买 TRX 可 USDT-TRC20 直付，租能量可 TRX 直付，都不用先充值。\n如需充值余额请联系客服 @eli881125。",
        "balance_info_store": "💰 <b>内部余额：{balance} USDT</b>\n━━━━━━━━━━━━━━\n充值方式：USDT-TRC20\n收款地址（点按复制）：\n<code>{recharge_address}</code>\n请在 Mini App「充值」页提交金额和交易哈希，管理员确认后到账。",
        "not_set": "（店主未配置）",
        "orders_empty": "🧾 暂无订单，去 Mini App 下一单吧。",
        "orders_header": "🧾 <b>最近订单</b>\n━━━━━━━━━━━━━━",
        "orders_empty_trx": "🧾 暂无订单。点 /trx 买 TRX，或 /energy 租能量。",
        "orders_header_trx": "🧾 <b>最近订单</b>\n━━━━━━━━━━━━━━",
        "query_failed": "⚠️ 查询失败：{error}\n请稍后再试，或联系客服 @eli881125。",
    },
    "en": {
        "welcome": "🛍️ <b>Welcome to the N6Store shop!</b>\n━━━━━━━━━━━━━━\nTop up your internal balance with USDT-TRC20 in the Mini App, then buy Telegram Premium / Stars, eSIM, chain gas and long-term SMS numbers.\n\n🪙 Tap \"Buy TRX\" to buy TRX\n🔋 Tap \"Rent Energy\" to rent TRON energy (cheaper USDT transfers)\nPay with balance or direct payment.\n━━━━━━━━━━━━━━\nCommands: /trx buy TRX · /energy rent energy · /balance · /orders · /help\n🆘 Support: @eli881125",
        "open_shop": "🛍️ Open Shop Mini App",
        "buy_trx": "🪙 Buy TRX",
        "rent_energy": "🔋 Rent Energy",
        "choose_package": "🪙 <b>Buy TRX</b> (Step 1/3)\n━━━━━━━━━━━━━━\nChoose how much TRX to buy 👇\n💡 Price follows the live market — final quote on the confirm screen.",
        "custom": "✏️ Custom amount",
        "custom_prompt": "✏️ <b>Custom amount</b> (Step 1/3)\nEnter TRX amount (1-1600):",
        "invalid_amount": "⚠️ Invalid amount. Enter a number between 1 and 1600:",
        "enter_address": "📥 <b>Receive address</b> (Step 2/3)\n━━━━━━━━━━━━━━\nEnter the Tron address to receive TRX (starts with T, 34 chars):\nExample: <code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n⚠️ Check carefully — TRX sent to a wrong address is lost forever!",
        "invalid_address": "⚠️ Invalid address (checksum mismatch). Please re-enter your Tron address:\nExample: <code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>",
        "quote": "🧾 <b>Order quote</b> (Step 3/3)\n━━━━━━━━━━━━━━\n🪙 Buy: <b>{amount} TRX</b>\n💵 Price: <b>{price} USDT</b>\n📥 Receive address:\n<code>{address}</code>\n━━━━━━━━━━━━━━\nChoose payment method 👇",
        "pay_balance": "💰 Pay with balance",
        "pay_usdt": "💵 Pay USDT-TRC20",
        "cancel": "❌ Cancel",
        "cancelled": "❌ Cancelled. Send /start for the main menu.",
        "confirm": "✅ <b>Confirm order</b>\n━━━━━━━━━━━━━━\n🪙 Buy: <b>{amount} TRX</b>\n💵 Price: <b>{price} USDT</b>\n📥 Receive address:\n<code>{address}</code>\n💳 Payment: <b>{method}</b>\n━━━━━━━━━━━━━━\n⚠️ Check the address before confirming — wrong address cannot be recovered.",
        "confirm_btn": "✅ Confirm",
        "back_btn": "⬅️ Back",
        "method_balance": "Internal balance",
        "method_usdt": "USDT-TRC20 direct",
        "quote_failed": "⚠️ Quote failed: {error}\nPlease try /trx again later, or contact support @eli881125.",
        "order_failed": "⚠️ Order failed: {error}\nPlease try again later, or contact support @eli881125.",
        "balance_success": "✅ <b>Success!</b>\n━━━━━━━━━━━━━━\n🪙 <b>{amount} TRX</b> is being sent to:\n<code>{address}</code>\n💵 Paid: <b>{price} USDT</b>, balance left: <b>{balance} USDT</b>",
        "balance_processing": "⏳ <b>Order processing</b>\n━━━━━━━━━━━━━━\n🪙 <b>{amount} TRX</b> will be sent to:\n<code>{address}</code>\n💵 Paid: <b>{price} USDT</b>, balance left: <b>{balance} USDT</b>\nCheck /orders later.",
        "balance_failed": "❌ <b>Order failed</b>\nPayment refunded to your balance (left: <b>{balance} USDT</b>).\nPlease try /trx again later, or contact support @eli881125.",
        "insufficient": "⚠️ <b>Insufficient balance</b> (need <b>{price} USDT</b>)\nTop up with USDT-TRC20 in the Mini App first, or restart /trx and pay USDT directly.",
        "usdt_instructions": "💵 <b>Pay USDT-TRC20</b>\n━━━━━━━━━━━━━━\n⏰ Send within <b>30 minutes</b> — after that the order expires.\n\n📥 Pay to (tap to copy):\n<code>{pay_address}</code>\n\n💰 Exact amount (tap to copy, must match to the last decimal):\n<code>{pay_amount}</code> USDT\n━━━━━━━━━━━━━━\n⚠️ The amount must be <b>EXACTLY</b> as shown (all decimals) — we match your payment by amount. Wrong amount cannot be delivered automatically.\n✅ After payment, <b>{amount} TRX</b> is sent automatically to:\n<code>{address}</code>\nI will notify you here. Do not pay twice.",
        "usdt_received": "✅ <b>Payment received</b>, sending your TRX…",
        "usdt_success": "✅ <b>Success!</b>\n━━━━━━━━━━━━━━\n🪙 <b>{amount} TRX</b> sent to:\n<code>{address}</code>\nThank you! Buy more with /trx, rent energy with /energy.",
        "usdt_failed_paid": "⚠️ <b>Delivery failed</b>\nWe received your payment but delivery failed. Your funds are safe — please contact support @eli881125 for a refund (order <code>{order_id}</code>).",
        "usdt_expired": "⌛ <b>Order expired</b> (no payment within 30 minutes)\nStart again with /trx and do <b>not</b> pay the old amount.\nAlready paid but nothing arrived? Contact support @eli881125.",
        "usdt_timeout": "⏳ Order still processing. Check /orders later or contact support @eli881125 (order <code>{order_id}</code>).",
        "energy_intro": "🔋 <b>Rent TRON energy</b> (Step 1/3)\n━━━━━━━━━━━━━━\nDon't burn ~<b>6.5 TRX</b> per USDT-TRC20 transfer — rent energy from only <b>2.5 TRX</b>, save over 60%!\n\n📌 Recipient already holds USDT → <b>65,000</b> is enough\n📌 Recipient has no USDT → you need <b>131,000</b>\n⚠️ Energy goes to <b>YOUR sending wallet</b>, not the recipient.\n━━━━━━━━━━━━━━\nChoose a package 👇\nNo TRX at all? Buy some first with /trx, then come back.",
        "energy_name_transfer": "⚡️ 1 transfer",
        "energy_name_65k": "🔋 65,000 Energy/1h",
        "energy_name_131k": "🔋 131,000 Energy/1h",
        "energy_coming_soon": "🔋 <b>Energy rental is coming soon!</b>\nMeanwhile you can buy TRX with /trx.\n🆘 Support: @eli881125",
        "energy_enter_address": "📥 <b>Energy receive address</b> (Step 2/3)\n━━━━━━━━━━━━━━\nEnter <b>your own wallet address that sends the USDT</b> (starts with T, 34 chars, must be activated):\nExample: <code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n⚠️ Energy is rented to the SENDER wallet — the recipient's address will not work! Check carefully.",
        "energy_quote": "🧾 <b>Order quote</b> (Step 3/3)\n━━━━━━━━━━━━━━\n🔋 Package: <b>{product}</b>\n💵 Price: <b>{price_trx} TRX</b>{price_usdt_part}\n📥 Receive address:\n<code>{address}</code>\n━━━━━━━━━━━━━━\nChoose payment method 👇",
        "energy_usdt_part": " ≈ {price_usdt} USDT",
        "energy_pay_balance": "💰 Balance ({price_usdt} USDT)",
        "energy_pay_trx": "⚡ Pay TRX ({price_trx} TRX)",
        "energy_confirm": "✅ <b>Confirm order</b>\n━━━━━━━━━━━━━━\n🔋 Package: <b>{product}</b>\n💵 Price: <b>{price}</b>\n📥 Receive address:\n<code>{address}</code>\n💳 Payment: <b>{method}</b>\n━━━━━━━━━━━━━━\n⚠️ Check the address: energy goes to the sender wallet.",
        "energy_method_balance": "Internal balance",
        "energy_method_trx": "TRX direct",
        "energy_balance_success": "✅ <b>Energy delivered!</b>\n━━━━━━━━━━━━━━\n🔋 Energy delegated to:\n<code>{address}</code>\nYou can send USDT now — please use it within the validity period.\n💵 Paid: <b>{price_usdt} USDT</b>, balance left: <b>{balance} USDT</b>",
        "energy_balance_processing": "⏳ <b>Delegating energy</b>\n━━━━━━━━━━━━━━\nArriving shortly at:\n<code>{address}</code>\n💵 Paid: <b>{price_usdt} USDT</b>, balance left: <b>{balance} USDT</b>\nCheck /orders later.",
        "energy_balance_failed": "❌ <b>Delivery failed</b>\nPayment refunded to your balance (left: <b>{balance} USDT</b>).\nPlease try /energy again later, or contact support @eli881125.",
        "energy_insufficient": "⚠️ <b>Insufficient balance</b> (need <b>{price_usdt} USDT</b>)\nTop up with USDT-TRC20 in the Mini App first, or restart /energy and pay TRX directly.",
        "energy_rate_unavailable": "⚠️ Balance payment is temporarily unavailable (rate unknown). Please restart /energy and pay TRX directly.",
        "energy_trx_instructions": "⚡ <b>Pay TRX</b>\n━━━━━━━━━━━━━━\n⏰ Send within <b>30 minutes</b> — after that the order expires.\n\n📥 Pay to (tap to copy):\n<code>{pay_address}</code>\n\n💰 Exact amount (tap to copy, must match to the last decimal):\n<code>{pay_amount}</code> TRX\n━━━━━━━━━━━━━━\n⚠️ The amount must be <b>EXACTLY</b> as shown (all decimals) — we match your payment by amount. Wrong amount cannot be delivered automatically.\n✅ After payment, energy is delegated automatically to:\n<code>{address}</code>\nI will notify you here. Do not pay twice.",
        "energy_received": "✅ <b>Payment received</b>, delegating energy…",
        "energy_success": "✅ <b>Energy delivered!</b>\n━━━━━━━━━━━━━━\n🔋 Energy delegated to:\n<code>{address}</code>\nYou can send USDT now — please use it within the validity period (1-hour packages: 1 hour; 1-transfer package: today).",
        "energy_failed_paid": "⚠️ <b>Delivery failed</b>\nWe received your payment but delivery failed. Your funds are safe — please contact support @eli881125 for a refund (order <code>{order_id}</code>).",
        "energy_expired": "⌛ <b>Order expired</b> (no payment within 30 minutes)\nStart again with /energy and do <b>not</b> pay the old amount.\nAlready paid but nothing arrived? Contact support @eli881125.",
        "energy_timeout": "⏳ Order still processing. Check /orders later or contact support @eli881125 (order <code>{order_id}</code>).",
        "help": "❓ <b>Help</b>\n━━━━━━━━━━━━━━\n/start open shop\n/trx buy TRX\n/energy rent TRON energy\n/balance check balance\n/orders recent orders\n/help help\n━━━━━━━━━━━━━━\n💰 Top up: USDT-TRC20 to the address shown in the Mini App, submit amount + tx hash, wait for admin confirmation.\n🆘 Support: @eli881125",
        # Dedicated TRX/energy bot (mode="trx") strings
        "welcome_trx": "⚡️ <b>TRX Energy — Cheap TRON Energy Rental</b>\nSend USDT-TRC20 cheaper, stop burning TRX!\n\n💸 Burning TRX directly: ~6.5 TRX per transfer\n🔋 Renting energy here: from only <b>2.5 TRX</b> — save over 60%!\n━━━━━━━━━━━━━━\n🔋 <b>ENERGY PRICE LIST</b>\n• 1 transfer (auto 131,000, partial refund if you use less): <b>2.5 TRX</b>\n• 65,000 Energy / 1 hour: <b>2.5 TRX</b>\n• 131,000 Energy / 1 hour: <b>4.5 TRX</b>\n📌 Recipient already holds USDT → 65,000 is enough\n📌 Recipient has no USDT → you need 131,000\n━━━━━━━━━━━━━━\n🪙 <b>BUY TRX</b>: pay USDT-TRC20, TRX delivered automatically, live market price.\n✅ Automatic 24/7, energy arrives in seconds\n✅ No KYC, no wallet connect, never asks for seed phrase\n✅ Pay direct with TRX/USDT, no top-up needed\n👇 Choose a service below\n🆘 Support: @eli881125",
        "help_trx": "❓ <b>FAQ</b>\n━━━━━━━━━━━━━━\n<b>How much energy for one USDT transfer?</b>\nRecipient already holds USDT: 65,000 is enough. Recipient has no USDT: you need 131,000. Not sure? Choose \"1 transfer\" — it auto-gives 131,000.\n\n<b>Which wallet receives the energy?</b>\nYour own wallet that sends the USDT, not the recipient. Enter the sender address.\n\n<b>How long is energy valid?</b>\n1-hour packages: use within 1 hour. 1-transfer package: valid today, reclaimed after use.\n\n<b>How do I pay?</b>\nRent energy: TRX direct or internal balance. Buy TRX: USDT-TRC20 direct or internal balance. For direct payment, send the EXACT amount with all decimals within 30 minutes — we match by amount and deliver automatically.\n\n<b>I have no TRX at all?</b>\nTap \"Buy TRX\" first and buy some TRX with USDT, then come back to rent energy.\n━━━━━━━━━━━━━━\n/start main menu · /trx buy TRX · /energy rent energy\n/balance · /orders\n🆘 Support: @eli881125",
        "btn_balance": "💰 Balance",
        "btn_orders": "🧾 Orders",
        "btn_help": "❓ Help",
        "insufficient_trx": "⚠️ <b>Insufficient balance</b> (need <b>{price} USDT</b>)\nRestart /trx and pay USDT-TRC20 directly, or contact support @eli881125 to top up.",
        "energy_insufficient_trx": "⚠️ <b>Insufficient balance</b> (need <b>{price_usdt} USDT</b>)\nRestart /energy and pay TRX directly, or contact support @eli881125 to top up.",
        "balance_info_trx": "💰 <b>Internal balance: {balance} USDT</b>\n━━━━━━━━━━━━━━\nBalance is optional: buy TRX with USDT-TRC20 direct payment, rent energy with TRX direct payment — no top-up needed.\nContact support @eli881125 if you want to top up.",
        "balance_info_store": "💰 <b>Internal balance: {balance} USDT</b>\n━━━━━━━━━━━━━━\nTop up with USDT-TRC20\nReceive address (tap to copy):\n<code>{recharge_address}</code>\nSubmit amount + tx hash on the Mini App \"Top up\" page; credited after admin confirmation.",
        "not_set": "(not configured by owner)",
        "orders_empty": "🧾 No orders yet. Place one in the Mini App.",
        "orders_header": "🧾 <b>Recent orders</b>\n━━━━━━━━━━━━━━",
        "orders_empty_trx": "🧾 No orders yet. Use /trx to buy TRX or /energy to rent energy.",
        "orders_header_trx": "🧾 <b>Recent orders</b>\n━━━━━━━━━━━━━━",
        "query_failed": "⚠️ Query failed: {error}\nPlease try again later, or contact support @eli881125.",
    },
    "vi": {
        "welcome": "🛍️ <b>Chào mừng bạn đến với cửa hàng N6Store!</b>\n━━━━━━━━━━━━━━\nNạp số dư nội bộ bằng USDT-TRC20 trong Mini App, rồi mua Telegram Premium / Stars, eSIM, phí gas và số nhận SMS dài hạn.\n\n🪙 Nhấn \"Mua TRX\" để mua TRX\n🔋 Nhấn \"Thuê năng lượng\" để thuê năng lượng TRON (chuyển USDT rẻ hơn)\nTrả bằng số dư hoặc trả trực tiếp đều được.\n━━━━━━━━━━━━━━\nLệnh: /trx mua TRX · /energy thuê năng lượng · /balance · /orders · /help\n🆘 Hỗ trợ: @eli881125",
        "open_shop": "🛍️ Mở Mini App cửa hàng",
        "buy_trx": "🪙 Mua TRX",
        "rent_energy": "🔋 Thuê Năng Lượng",
        "choose_package": "🪙 <b>Mua TRX</b> (Bước 1/3)\n━━━━━━━━━━━━━━\nChọn số lượng TRX muốn mua 👇\n💡 Giá theo thị trường trực tiếp — báo giá cuối ở màn hình xác nhận.",
        "custom": "✏️ Số lượng tùy chỉnh",
        "custom_prompt": "✏️ <b>Số lượng tùy chỉnh</b> (Bước 1/3)\nNhập số lượng TRX (1-1600):",
        "invalid_amount": "⚠️ Số lượng không hợp lệ. Nhập số từ 1 đến 1600:",
        "enter_address": "📥 <b>Địa chỉ nhận</b> (Bước 2/3)\n━━━━━━━━━━━━━━\nNhập địa chỉ Tron nhận TRX (bắt đầu bằng T, 34 ký tự):\nVí dụ: <code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n⚠️ Kiểm tra kỹ — gửi nhầm địa chỉ là mất TRX, không lấy lại được!",
        "invalid_address": "⚠️ Địa chỉ không hợp lệ (sai checksum). Vui lòng nhập lại địa chỉ Tron:\nVí dụ: <code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>",
        "quote": "🧾 <b>Báo giá đơn hàng</b> (Bước 3/3)\n━━━━━━━━━━━━━━\n🪙 Mua: <b>{amount} TRX</b>\n💵 Giá: <b>{price} USDT</b>\n📥 Địa chỉ nhận:\n<code>{address}</code>\n━━━━━━━━━━━━━━\nChọn phương thức thanh toán 👇",
        "pay_balance": "💰 Trả bằng số dư",
        "pay_usdt": "💵 Trả USDT-TRC20",
        "cancel": "❌ Hủy",
        "cancelled": "❌ Đã hủy. Gửi /start để về menu chính.",
        "confirm": "✅ <b>Xác nhận đơn hàng</b>\n━━━━━━━━━━━━━━\n🪙 Mua: <b>{amount} TRX</b>\n💵 Giá: <b>{price} USDT</b>\n📥 Địa chỉ nhận:\n<code>{address}</code>\n💳 Thanh toán: <b>{method}</b>\n━━━━━━━━━━━━━━\n⚠️ Kiểm tra địa chỉ trước khi xác nhận — sai địa chỉ không lấy lại được.",
        "confirm_btn": "✅ Xác nhận",
        "back_btn": "⬅️ Quay lại",
        "method_balance": "Số dư nội bộ",
        "method_usdt": "USDT-TRC20 trực tiếp",
        "quote_failed": "⚠️ Báo giá thất bại: {error}\nVui lòng thử lại /trx sau, hoặc liên hệ hỗ trợ @eli881125.",
        "order_failed": "⚠️ Đặt hàng thất bại: {error}\nVui lòng thử lại sau, hoặc liên hệ hỗ trợ @eli881125.",
        "balance_success": "✅ <b>Thành công!</b>\n━━━━━━━━━━━━━━\n🪙 <b>{amount} TRX</b> đang được gửi đến:\n<code>{address}</code>\n💵 Đã trả: <b>{price} USDT</b>, số dư còn: <b>{balance} USDT</b>",
        "balance_processing": "⏳ <b>Đơn đang xử lý</b>\n━━━━━━━━━━━━━━\n🪙 <b>{amount} TRX</b> sẽ được gửi đến:\n<code>{address}</code>\n💵 Đã trả: <b>{price} USDT</b>, số dư còn: <b>{balance} USDT</b>\nKiểm tra /orders sau.",
        "balance_failed": "❌ <b>Đặt hàng thất bại</b>\nTiền đã hoàn về số dư (còn <b>{balance} USDT</b>).\nVui lòng thử lại /trx sau, hoặc liên hệ hỗ trợ @eli881125.",
        "insufficient": "⚠️ <b>Số dư không đủ</b> (cần <b>{price} USDT</b>)\nHãy nạp USDT-TRC20 trong Mini App trước, hoặc /trx lại và trả USDT trực tiếp.",
        "usdt_instructions": "💵 <b>Thanh toán USDT-TRC20</b>\n━━━━━━━━━━━━━━\n⏰ Chuyển trong <b>30 phút</b> — quá hạn đơn sẽ hết hiệu lực.\n\n📥 Địa chỉ nhận (nhấn để copy):\n<code>{pay_address}</code>\n\n💰 Số tiền chính xác (nhấn để copy, phải khớp từng số thập phân):\n<code>{pay_amount}</code> USDT\n━━━━━━━━━━━━━━\n⚠️ Số tiền phải <b>ĐÚNG</b> như trên (gồm mọi số thập phân) — hệ thống nhận đơn theo số tiền. Sai số tiền sẽ không giao tự động được.\n✅ Khi nhận được tiền, <b>{amount} TRX</b> sẽ tự động gửi đến:\n<code>{address}</code>\nTôi sẽ thông báo tại đây. Đừng chuyển hai lần.",
        "usdt_received": "✅ <b>Đã nhận thanh toán</b>, đang gửi TRX…",
        "usdt_success": "✅ <b>Thành công!</b>\n━━━━━━━━━━━━━━\n🪙 <b>{amount} TRX</b> đã gửi đến:\n<code>{address}</code>\nCảm ơn bạn! Mua thêm bằng /trx, thuê năng lượng bằng /energy.",
        "usdt_failed_paid": "⚠️ <b>Giao thất bại</b>\nĐã nhận thanh toán nhưng giao thất bại. Tiền của bạn an toàn — vui lòng liên hệ hỗ trợ @eli881125 để hoàn tiền (đơn <code>{order_id}</code>).",
        "usdt_expired": "⌛ <b>Đơn đã hết hạn</b> (không thanh toán trong 30 phút)\nHãy /trx lại và <b>đừng</b> chuyển theo số tiền cũ.\nĐã chuyển mà chưa nhận được? Liên hệ hỗ trợ @eli881125.",
        "usdt_timeout": "⏳ Đơn vẫn đang xử lý. Kiểm tra /orders sau hoặc liên hệ hỗ trợ @eli881125 (đơn <code>{order_id}</code>).",
        "energy_intro": "🔋 <b>Thuê năng lượng TRON</b> (Bước 1/3)\n━━━━━━━━━━━━━━\nĐừng đốt ~<b>6.5 TRX</b> cho mỗi lần chuyển USDT-TRC20 — thuê năng lượng chỉ từ <b>2.5 TRX</b>, tiết kiệm hơn 60%!\n\n📌 Người nhận đã có USDT → <b>65.000</b> là đủ\n📌 Người nhận chưa có USDT → cần <b>131.000</b>\n⚠️ Năng lượng về <b>ví gửi của BẠN</b>, không phải ví người nhận.\n━━━━━━━━━━━━━━\nChọn gói 👇\nChưa có TRX nào? Mua trước bằng /trx rồi quay lại nhé.",
        "energy_name_transfer": "⚡️ 1 lần chuyển",
        "energy_name_65k": "🔋 65.000 Energy/1h",
        "energy_name_131k": "🔋 131.000 Energy/1h",
        "energy_coming_soon": "🔋 <b>Thuê năng lượng sắp ra mắt!</b>\nTrong lúc chờ, bạn có thể mua TRX bằng /trx.\n🆘 Hỗ trợ: @eli881125",
        "energy_enter_address": "📥 <b>Địa chỉ nhận năng lượng</b> (Bước 2/3)\n━━━━━━━━━━━━━━\nNhập địa chỉ <b>ví của bạn dùng để gửi USDT</b> (bắt đầu bằng T, 34 ký tự, đã kích hoạt):\nVí dụ: <code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n⚠️ Năng lượng thuê về ví GỬI — điền địa chỉ người nhận sẽ không dùng được! Kiểm tra kỹ nhé.",
        "energy_quote": "🧾 <b>Báo giá đơn hàng</b> (Bước 3/3)\n━━━━━━━━━━━━━━\n🔋 Gói: <b>{product}</b>\n💵 Giá: <b>{price_trx} TRX</b>{price_usdt_part}\n📥 Địa chỉ nhận:\n<code>{address}</code>\n━━━━━━━━━━━━━━\nChọn phương thức thanh toán 👇",
        "energy_usdt_part": " ≈ {price_usdt} USDT",
        "energy_pay_balance": "💰 Số dư ({price_usdt} USDT)",
        "energy_pay_trx": "⚡ Trả TRX ({price_trx} TRX)",
        "energy_confirm": "✅ <b>Xác nhận đơn hàng</b>\n━━━━━━━━━━━━━━\n🔋 Gói: <b>{product}</b>\n💵 Giá: <b>{price}</b>\n📥 Địa chỉ nhận:\n<code>{address}</code>\n💳 Thanh toán: <b>{method}</b>\n━━━━━━━━━━━━━━\n⚠️ Kiểm tra địa chỉ: năng lượng về ví gửi.",
        "energy_method_balance": "Số dư nội bộ",
        "energy_method_trx": "TRX trực tiếp",
        "energy_balance_success": "✅ <b>Năng lượng đã về!</b>\n━━━━━━━━━━━━━━\n🔋 Năng lượng đã ủy quyền đến:\n<code>{address}</code>\nBạn chuyển USDT được rồi — hãy dùng trong thời hạn hiệu lực.\n💵 Đã trả: <b>{price_usdt} USDT</b>, số dư còn: <b>{balance} USDT</b>",
        "energy_balance_processing": "⏳ <b>Đang ủy quyền năng lượng</b>\n━━━━━━━━━━━━━━\nSắp đến:\n<code>{address}</code>\n💵 Đã trả: <b>{price_usdt} USDT</b>, số dư còn: <b>{balance} USDT</b>\nKiểm tra /orders sau.",
        "energy_balance_failed": "❌ <b>Giao thất bại</b>\nTiền đã hoàn về số dư (còn <b>{balance} USDT</b>).\nVui lòng thử lại /energy sau, hoặc liên hệ hỗ trợ @eli881125.",
        "energy_insufficient": "⚠️ <b>Số dư không đủ</b> (cần <b>{price_usdt} USDT</b>)\nHãy nạp USDT-TRC20 trong Mini App trước, hoặc /energy lại và trả TRX trực tiếp.",
        "energy_rate_unavailable": "⚠️ Tạm thời không trả bằng số dư được (không có tỷ giá). Vui lòng /energy lại và trả TRX trực tiếp.",
        "energy_trx_instructions": "⚡ <b>Thanh toán TRX</b>\n━━━━━━━━━━━━━━\n⏰ Chuyển trong <b>30 phút</b> — quá hạn đơn sẽ hết hiệu lực.\n\n📥 Địa chỉ nhận (nhấn để copy):\n<code>{pay_address}</code>\n\n💰 Số tiền chính xác (nhấn để copy, phải khớp từng số thập phân):\n<code>{pay_amount}</code> TRX\n━━━━━━━━━━━━━━\n⚠️ Số tiền phải <b>ĐÚNG</b> như trên (gồm mọi số thập phân) — hệ thống nhận đơn theo số tiền. Sai số tiền sẽ không giao tự động được.\n✅ Khi nhận được tiền, năng lượng sẽ tự động ủy quyền đến:\n<code>{address}</code>\nTôi sẽ thông báo tại đây. Đừng chuyển hai lần.",
        "energy_received": "✅ <b>Đã nhận thanh toán</b>, đang ủy quyền năng lượng…",
        "energy_success": "✅ <b>Năng lượng đã về!</b>\n━━━━━━━━━━━━━━\n🔋 Năng lượng đã ủy quyền đến:\n<code>{address}</code>\nBạn chuyển USDT được rồi — hãy dùng trong thời hạn hiệu lực (gói 1 giờ: trong 1 giờ; gói 1 lần chuyển: trong hôm nay).",
        "energy_failed_paid": "⚠️ <b>Giao thất bại</b>\nĐã nhận thanh toán nhưng giao thất bại. Tiền của bạn an toàn — vui lòng liên hệ hỗ trợ @eli881125 để hoàn tiền (đơn <code>{order_id}</code>).",
        "energy_expired": "⌛ <b>Đơn đã hết hạn</b> (không thanh toán trong 30 phút)\nHãy /energy lại và <b>đừng</b> chuyển theo số tiền cũ.\nĐã chuyển mà chưa nhận được? Liên hệ hỗ trợ @eli881125.",
        "energy_timeout": "⏳ Đơn vẫn đang xử lý. Kiểm tra /orders sau hoặc liên hệ hỗ trợ @eli881125 (đơn <code>{order_id}</code>).",
        "help": "❓ <b>Trợ giúp</b>\n━━━━━━━━━━━━━━\n/start mở cửa hàng\n/trx mua TRX\n/energy thuê năng lượng TRON\n/balance xem số dư\n/orders đơn gần đây\n/help trợ giúp\n━━━━━━━━━━━━━━\n💰 Nạp tiền: USDT-TRC20 đến địa chỉ trong Mini App, gửi số tiền + mã giao dịch, chờ quản trị viên xác nhận.\n🆘 Hỗ trợ: @eli881125",
        # Bot TRX/năng lượng riêng (mode="trx")
        "welcome_trx": "⚡️ <b>TRX Energy — Thuê Năng Lượng Giá Rẻ</b>\nChuyển USDT-TRC20 rẻ hơn, không đốt TRX!\n\n💸 Đốt TRX trực tiếp: ~6.5 TRX/lần chuyển\n🔋 Thuê năng lượng tại đây: chỉ từ <b>2.5 TRX</b> — tiết kiệm hơn 60%!\n━━━━━━━━━━━━━━\n🔋 <b>BẢNG GIÁ NĂNG LƯỢNG</b>\n• 1 lần chuyển (tự động cấp 131.000, dùng ít hoàn một phần): <b>2.5 TRX</b>\n• 65.000 Energy / 1 giờ: <b>2.5 TRX</b>\n• 131.000 Energy / 1 giờ: <b>4.5 TRX</b>\n📌 Người nhận đã có USDT → 65.000 là đủ\n📌 Người nhận chưa có USDT → cần 131.000\n━━━━━━━━━━━━━━\n🪙 <b>MUA TRX</b>: trả USDT-TRC20, nhận TRX tự động, giá cập nhật theo thị trường.\n✅ Tự động 24/7, năng lượng về trong vài giây\n✅ Không KYC, không kết nối ví, không bao giờ hỏi seed phrase\n✅ Trả trực tiếp bằng TRX/USDT, không cần nạp trước\n👇 Chọn dịch vụ bên dưới\n🆘 Hỗ trợ: @eli881125",
        "help_trx": "❓ <b>Câu hỏi thường gặp</b>\n━━━━━━━━━━━━━━\n<b>Chuyển 1 lần USDT cần bao nhiêu năng lượng?</b>\nNgười nhận đã có USDT: 65.000 là đủ. Người nhận chưa có USDT: cần 131.000. Không chắc thì chọn \"1 lần chuyển\" — tự động cấp 131.000.\n\n<b>Năng lượng về ví nào?</b>\nVề ví của bạn dùng để gửi USDT, không phải ví người nhận. Khi điền địa chỉ hãy điền địa chỉ ví gửi.\n\n<b>Năng lượng có hiệu lực bao lâu?</b>\nGói 1 giờ: dùng trong 1 giờ. Gói 1 lần chuyển: hiệu lực trong hôm nay, dùng xong sẽ thu hồi.\n\n<b>Thanh toán thế nào?</b>\nThuê năng lượng: trả TRX trực tiếp hoặc số dư nội bộ. Mua TRX: trả USDT-TRC20 trực tiếp hoặc số dư nội bộ. Khi trả trực tiếp, hãy chuyển ĐÚNG số tiền gồm mọi số thập phân trong 30 phút — hệ thống nhận đơn theo số tiền và giao tự động.\n\n<b>Chưa có TRX nào thì sao?</b>\nNhấn \"Mua TRX\" trước, dùng USDT mua ít TRX rồi quay lại thuê năng lượng.\n━━━━━━━━━━━━━━\n/start menu chính · /trx mua TRX · /energy thuê năng lượng\n/balance số dư · /orders đơn hàng\n🆘 Hỗ trợ: @eli881125",
        "btn_balance": "💰 Số dư",
        "btn_orders": "🧾 Đơn hàng",
        "btn_help": "❓ Hướng dẫn",
        "insufficient_trx": "⚠️ <b>Số dư không đủ</b> (cần <b>{price} USDT</b>)\nHãy /trx lại và trả USDT-TRC20 trực tiếp, hoặc liên hệ hỗ trợ @eli881125 để nạp số dư.",
        "energy_insufficient_trx": "⚠️ <b>Số dư không đủ</b> (cần <b>{price_usdt} USDT</b>)\nHãy /energy lại và trả TRX trực tiếp, hoặc liên hệ hỗ trợ @eli881125 để nạp số dư.",
        "balance_info_trx": "💰 <b>Số dư nội bộ: {balance} USDT</b>\n━━━━━━━━━━━━━━\nSố dư là tùy chọn: mua TRX trả USDT-TRC20 trực tiếp, thuê năng lượng trả TRX trực tiếp — không cần nạp trước.\nLiên hệ hỗ trợ @eli881125 nếu muốn nạp số dư.",
        "balance_info_store": "💰 <b>Số dư nội bộ: {balance} USDT</b>\n━━━━━━━━━━━━━━\nNạp bằng USDT-TRC20\nĐịa chỉ nhận (nhấn để copy):\n<code>{recharge_address}</code>\nGửi số tiền + mã giao dịch ở trang nạp tiền trong Mini App; quản trị viên xác nhận xong sẽ cộng số dư.",
        "not_set": "(chủ shop chưa cấu hình)",
        "orders_empty": "🧾 Chưa có đơn nào. Hãy đặt một đơn trong Mini App.",
        "orders_header": "🧾 <b>Đơn gần đây</b>\n━━━━━━━━━━━━━━",
        "orders_empty_trx": "🧾 Chưa có đơn nào. Dùng /trx để mua TRX hoặc /energy để thuê năng lượng.",
        "orders_header_trx": "🧾 <b>Đơn gần đây</b>\n━━━━━━━━━━━━━━",
        "query_failed": "⚠️ Truy vấn thất bại: {error}\nVui lòng thử lại sau, hoặc liên hệ hỗ trợ @eli881125.",
    },
}


def _lang(update: Update) -> str:
    code = (update.effective_user.language_code or "").lower()
    if code.startswith("zh"):
        return "zh"
    if code.startswith("vi"):
        return "vi"
    return "en"


def _fmt(lang: str, key: str, **kw) -> str:
    """文案含 HTML 标签（parse_mode=HTML），所有动态值先转义再填入，
    防止用户名/地址/错误信息里的 <>& 破坏排版或注入标签。"""
    return I18N[lang][key].format(
        **{k: html.escape(str(v)) for k, v in kw.items()})


def t(update: Update, key: str, **kw) -> str:
    return _fmt(_lang(update), key, **kw)


def _headers(user: Update):
    return {"X-Internal-Token": INTERNAL_TOKEN,
            "X-Telegram-Id": str(user.effective_user.id),
            "X-Telegram-Username": user.effective_user.username or ""}


def _get(path: str, user: Update):
    r = httpx.get(f"{BACKEND}{path}", headers=_headers(user), timeout=20)
    return r.json()


async def _api(update: Update, method: str, path: str, payload: dict | None = None):
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.request(method, f"{BACKEND}{path}",
                                 headers=_headers(update), json=payload)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {"detail": r.text[:200]}


def _err_text(data: dict) -> str:
    return str(data.get("detail") or data.get("message") or data.get("error") or data)


# ---------- 基础命令 ----------
def _mode(ctx: ContextTypes.DEFAULT_TYPE) -> str:
    """机器人模式：build_application 写入 bot_data，缺省 store（商店机器人）。"""
    try:
        return ctx.application.bot_data.get("mode", "store")
    except Exception:
        return "store"


def _start_text(update: Update, mode: str) -> str:
    return t(update, "welcome_trx" if mode == "trx" else "welcome")


def _start_keyboard(update: Update, mode: str) -> InlineKeyboardMarkup:
    if mode == "trx":
        # 独立 TRX/能量机器人：无商店 Mini App 按钮
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(t(update, "rent_energy"),
                                  callback_data="energy_start"),
             InlineKeyboardButton(t(update, "buy_trx"), callback_data="trx_start")],
            [InlineKeyboardButton(t(update, "btn_balance"),
                                  callback_data="menu_balance"),
             InlineKeyboardButton(t(update, "btn_orders"),
                                  callback_data="menu_orders"),
             InlineKeyboardButton(t(update, "btn_help"),
                                  callback_data="menu_help")],
        ])
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(t(update, "open_shop"),
                              web_app=WebAppInfo(url=MINI_APP_URL))],
        [InlineKeyboardButton(t(update, "buy_trx"), callback_data="trx_start"),
         InlineKeyboardButton(t(update, "rent_energy"),
                              callback_data="energy_start")],
    ])


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    mode = _mode(ctx)
    await update.effective_message.reply_text(
        _start_text(update, mode), reply_markup=_start_keyboard(update, mode))


async def balance(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    try:
        me = _get("/api/user/me", update)
        if _mode(ctx) == "trx":
            await update.effective_message.reply_text(
                t(update, "balance_info_trx", balance=me.get("balance")))
        else:
            await update.effective_message.reply_text(t(
                update, "balance_info_store", balance=me.get("balance"),
                recharge_address=me.get("recharge_address")
                or t(update, "not_set")))
    except Exception as e:
        await update.effective_message.reply_text(
            t(update, "query_failed", error=str(e)))


async def orders(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    trx_mode = _mode(ctx) == "trx"
    try:
        data = _get("/api/user/orders?limit=10", update)
        items = data.get("items", [])
        if not items:
            await update.effective_message.reply_text(
                t(update, "orders_empty_trx" if trx_mode else "orders_empty"))
            return
        esc = lambda v: html.escape(str(v))  # noqa: E731
        lines = [f"• {esc(o['product_code'])} {esc(o.get('plan_code') or '')}"
                 f"｜<b>{esc(o['amount'])} USDT</b>｜{esc(o['status'])}"
                 f"｜<code>{esc(o['external_order_no'])}</code>"
                 for o in items]
        header = t(update, "orders_header_trx" if trx_mode else "orders_header")
        await update.effective_message.reply_text(header + "\n" + "\n".join(lines))
    except Exception as e:
        await update.effective_message.reply_text(
            t(update, "query_failed", error=str(e)))


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    await update.effective_message.reply_text(
        t(update, "help_trx" if _mode(ctx) == "trx" else "help"))


# ---------- /trx 买币流程 ----------
def _cancel_kb(update: Update, prefix: str = "trx"):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(t(update, "cancel"),
                               callback_data=f"{prefix}_cancel")]])


async def trx_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("trx", None)
    rows = [[InlineKeyboardButton(f"🪙 {n} TRX", callback_data=f"trx_pkg_{n}")
             for n in TRX_PACKAGES[:2]],
            [InlineKeyboardButton(f"🪙 {n} TRX", callback_data=f"trx_pkg_{n}")
             for n in TRX_PACKAGES[2:]],
            [InlineKeyboardButton(t(update, "custom"), callback_data="trx_pkg_custom")],
            [InlineKeyboardButton(t(update, "cancel"), callback_data="trx_cancel")]]
    text = t(update, "choose_package")
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(
            text, reply_markup=InlineKeyboardMarkup(rows))
    else:
        await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))
    return PKG


async def trx_package(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    choice = q.data.removeprefix("trx_pkg_")
    if choice == "custom":
        await q.message.reply_text(t(update, "custom_prompt"),
                                   reply_markup=_cancel_kb(update))
        return CUSTOM
    ctx.user_data["trx"] = {"coin_amount": choice}
    await q.message.reply_text(t(update, "enter_address"),
                               reply_markup=_cancel_kb(update))
    return ADDRESS


async def trx_custom_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or "").strip()
    try:
        amount = Decimal(raw)
        ok = amount.is_finite() and Decimal(1) <= amount <= Decimal(1600)
    except InvalidOperation:
        ok = False
    if not ok:
        await update.message.reply_text(t(update, "invalid_amount"),
                                        reply_markup=_cancel_kb(update))
        return CUSTOM
    ctx.user_data["trx"] = {"coin_amount": format(amount.normalize(), "f")}
    await update.message.reply_text(t(update, "enter_address"),
                                    reply_markup=_cancel_kb(update))
    return ADDRESS


async def _show_quote(update: Update, ctx: ContextTypes.DEFAULT_TYPE, message):
    d = ctx.user_data["trx"]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(t(update, "pay_balance"), callback_data="trx_pay_balance")],
        [InlineKeyboardButton(t(update, "pay_usdt"), callback_data="trx_pay_usdt")],
        [InlineKeyboardButton(t(update, "cancel"), callback_data="trx_cancel")],
    ])
    await message.reply_text(
        t(update, "quote", amount=d["coin_amount"], price=d["sell_price"],
          address=d["to_address"]),
        reply_markup=kb)
    return PAY


async def trx_address(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    address = (update.message.text or "").strip()
    if not valid_tron_address(address):
        await update.message.reply_text(t(update, "invalid_address"),
                                        reply_markup=_cancel_kb(update))
        return ADDRESS
    d = ctx.user_data.setdefault("trx", {})
    d["to_address"] = address
    try:
        status, data = await _api(update, "POST", "/api/trx/quote",
                                  {"coin_amount": d["coin_amount"],
                                   "to_address": address})
    except Exception as e:
        await update.message.reply_text(t(update, "quote_failed", error=str(e)))
        return ConversationHandler.END
    if status != 200:
        await update.message.reply_text(
            t(update, "quote_failed", error=_err_text(data)))
        return ConversationHandler.END
    d["sell_price"] = data["sell_price"]
    return await _show_quote(update, ctx, update.message)


async def trx_pay_method(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = ctx.user_data["trx"]
    d["pay_method"] = q.data.removeprefix("trx_pay_")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(t(update, "confirm_btn"), callback_data="trx_confirm")],
        [InlineKeyboardButton(t(update, "back_btn"), callback_data="trx_back")],
        [InlineKeyboardButton(t(update, "cancel"), callback_data="trx_cancel")],
    ])
    await q.message.reply_text(
        t(update, "confirm", amount=d["coin_amount"], price=d["sell_price"],
          address=d["to_address"],
          method=t(update, f"method_{d['pay_method']}")),
        reply_markup=kb)
    return CONFIRM


async def _watch_usdt_order(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                            order_id: int, msg_id: int, amount: str, address: str):
    """每 15 秒查一次直付订单状态，到终态通知用户（最长约 35 分钟）。"""
    chat_id = update.effective_chat.id
    lang = _lang(update)
    deadline = asyncio.get_event_loop().time() + 35 * 60
    announced_paid = False
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(15)
        try:
            status, data = await _api(update, "GET", f"/api/trx/order/{order_id}")
        except Exception:
            continue
        if status != 200:
            continue
        st = data.get("status")
        if st in ("paid", "processing") and not announced_paid:
            announced_paid = True
            try:
                await ctx.bot.edit_message_text(
                    I18N[lang]["usdt_received"], chat_id=chat_id, message_id=msg_id)
            except Exception:
                pass
        elif st == "success":
            await ctx.bot.send_message(
                chat_id, _fmt(lang, "usdt_success", amount=amount, address=address))
            return
        elif st == "failed_paid":
            await ctx.bot.send_message(
                chat_id, _fmt(lang, "usdt_failed_paid", order_id=order_id))
            return
        elif st == "expired":
            await ctx.bot.send_message(chat_id, I18N[lang]["usdt_expired"])
            return
    await ctx.bot.send_message(
        chat_id, _fmt(lang, "usdt_timeout", order_id=order_id))


async def trx_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = ctx.user_data["trx"]
    if q.data == "trx_back":
        return await _show_quote(update, ctx, q.message)
    try:
        status, data = await _api(update, "POST", "/api/trx/order",
                                  {"coin_amount": d["coin_amount"],
                                   "to_address": d["to_address"],
                                   "pay_method": d["pay_method"]})
    except Exception as e:
        await q.message.reply_text(t(update, "order_failed", error=str(e)))
        return ConversationHandler.END

    if d["pay_method"] == "balance":
        if status == 402:
            if _mode(ctx) == "trx":
                await q.message.reply_text(
                    t(update, "insufficient_trx", price=d["sell_price"]))
            else:
                kb = InlineKeyboardMarkup([[InlineKeyboardButton(
                    t(update, "open_shop"), web_app=WebAppInfo(url=MINI_APP_URL))]])
                await q.message.reply_text(
                    t(update, "insufficient", price=d["sell_price"]), reply_markup=kb)
        elif status != 200:
            await q.message.reply_text(
                t(update, "order_failed", error=_err_text(data)))
        elif data.get("status") in ("success", "partial_success"):
            await q.message.reply_text(t(
                update, "balance_success", amount=d["coin_amount"],
                address=d["to_address"], price=data["amount"],
                balance=data["balance_after"]))
        elif data.get("status") == "processing":
            await q.message.reply_text(t(
                update, "balance_processing", amount=d["coin_amount"],
                address=d["to_address"], price=data["amount"],
                balance=data["balance_after"]))
        else:  # failed / refunded：已退款
            await q.message.reply_text(t(
                update, "balance_failed", balance=data.get("balance_after", "?")))
        return ConversationHandler.END

    # USDT 直付
    if status != 200:
        await q.message.reply_text(t(update, "order_failed", error=_err_text(data)))
        return ConversationHandler.END
    msg = await q.message.reply_text(t(
        update, "usdt_instructions", pay_address=data["pay_address"],
        pay_amount=data["pay_amount"], amount=d["coin_amount"],
        address=d["to_address"]))
    ctx.application.create_task(_watch_usdt_order(
        update, ctx, data["order_id"], msg.message_id,
        d["coin_amount"], d["to_address"]))
    return ConversationHandler.END


async def trx_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("trx", None)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(t(update, "cancelled"))
    else:
        await update.message.reply_text(t(update, "cancelled"))
    return ConversationHandler.END


# ---------- /energy 租能量流程 ----------
def _trim_price(s: str) -> str:
    return s.rstrip("0").rstrip(".") if "." in s else s


async def energy_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("energy", None)
    message = (update.callback_query.message if update.callback_query
               else update.message)
    if update.callback_query:
        await update.callback_query.answer()
    try:
        status, data = await _api(update, "GET", "/api/energy/products")
    except Exception as e:
        await message.reply_text(t(update, "quote_failed", error=str(e)))
        return ConversationHandler.END
    if status == 503:  # TRXX 未配置，功能未启用
        await message.reply_text(t(update, "energy_coming_soon"))
        return ConversationHandler.END
    if status != 200:
        await message.reply_text(t(update, "quote_failed", error=_err_text(data)))
        return ConversationHandler.END
    products = {i["product"]: i for i in data.get("items", [])}
    ctx.user_data["energy"] = {"products": products}
    rows = [[InlineKeyboardButton(
        f"{t(update, f'energy_name_{code}')} — "
        f"{_trim_price(products[code]['price_trx'])} TRX",
        callback_data=f"energy_pkg_{code}")]
        for code in ENERGY_PRODUCTS if code in products]
    rows.append([InlineKeyboardButton(t(update, "cancel"),
                                      callback_data="energy_cancel")])
    await message.reply_text(t(update, "energy_intro"),
                             reply_markup=InlineKeyboardMarkup(rows))
    return E_PKG


async def energy_package(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ctx.user_data["energy"]["product"] = q.data.removeprefix("energy_pkg_")
    await q.message.reply_text(t(update, "energy_enter_address"),
                               reply_markup=_cancel_kb(update, "energy"))
    return E_ADDRESS


async def _energy_show_quote(update: Update, ctx: ContextTypes.DEFAULT_TYPE, message):
    d = ctx.user_data["energy"]
    item = d["products"][d["product"]]
    rows = []
    if item.get("price_usdt"):
        rows.append([InlineKeyboardButton(
            t(update, "energy_pay_balance",
              price_usdt=_trim_price(item["price_usdt"])),
            callback_data="energy_pay_balance")])
    rows.append([InlineKeyboardButton(
        t(update, "energy_pay_trx", price_trx=_trim_price(item["price_trx"])),
        callback_data="energy_pay_trx")])
    rows.append([InlineKeyboardButton(t(update, "cancel"),
                                      callback_data="energy_cancel")])
    usdt_part = (t(update, "energy_usdt_part",
                   price_usdt=_trim_price(item["price_usdt"]))
                 if item.get("price_usdt") else "")
    await message.reply_text(
        t(update, "energy_quote",
          product=t(update, f"energy_name_{d['product']}"),
          price_trx=_trim_price(item["price_trx"]), price_usdt_part=usdt_part,
          address=d["receive_address"]),
        reply_markup=InlineKeyboardMarkup(rows))
    return E_PAY


async def energy_address(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    address = (update.message.text or "").strip()
    if not valid_tron_address(address):
        await update.message.reply_text(t(update, "invalid_address"),
                                        reply_markup=_cancel_kb(update, "energy"))
        return E_ADDRESS
    ctx.user_data["energy"]["receive_address"] = address
    return await _energy_show_quote(update, ctx, update.message)


async def energy_pay_method(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = ctx.user_data["energy"]
    d["pay_method"] = q.data.removeprefix("energy_pay_")
    item = d["products"][d["product"]]
    price = (f"{_trim_price(item['price_usdt'])} USDT"
             if d["pay_method"] == "balance"
             else f"{_trim_price(item['price_trx'])} TRX")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(t(update, "confirm_btn"),
                              callback_data="energy_confirm")],
        [InlineKeyboardButton(t(update, "back_btn"), callback_data="energy_back")],
        [InlineKeyboardButton(t(update, "cancel"), callback_data="energy_cancel")],
    ])
    await q.message.reply_text(
        t(update, "energy_confirm",
          product=t(update, f"energy_name_{d['product']}"), price=price,
          address=d["receive_address"],
          method=t(update, f"energy_method_{d['pay_method']}")),
        reply_markup=kb)
    return E_CONFIRM


async def _watch_energy_order(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                              order_id: int, msg_id: int, address: str):
    """每 15 秒查一次能量直付订单状态，到终态通知用户（最长约 35 分钟）。"""
    chat_id = update.effective_chat.id
    lang = _lang(update)
    deadline = asyncio.get_event_loop().time() + 35 * 60
    announced_paid = False
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(15)
        try:
            status, data = await _api(update, "GET", f"/api/energy/order/{order_id}")
        except Exception:
            continue
        if status != 200:
            continue
        st = data.get("status")
        if st in ("paid", "processing") and not announced_paid:
            announced_paid = True
            try:
                await ctx.bot.edit_message_text(
                    I18N[lang]["energy_received"], chat_id=chat_id, message_id=msg_id)
            except Exception:
                pass
        elif st == "success":
            await ctx.bot.send_message(
                chat_id, _fmt(lang, "energy_success", address=address))
            return
        elif st == "failed_paid":
            await ctx.bot.send_message(
                chat_id, _fmt(lang, "energy_failed_paid", order_id=order_id))
            return
        elif st == "expired":
            await ctx.bot.send_message(chat_id, I18N[lang]["energy_expired"])
            return
    await ctx.bot.send_message(
        chat_id, _fmt(lang, "energy_timeout", order_id=order_id))


async def energy_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = ctx.user_data["energy"]
    if q.data == "energy_back":
        return await _energy_show_quote(update, ctx, q.message)
    item = d["products"][d["product"]]
    try:
        status, data = await _api(update, "POST", "/api/energy/order",
                                  {"product": d["product"],
                                   "receive_address": d["receive_address"],
                                   "pay_method": d["pay_method"]})
    except Exception as e:
        await q.message.reply_text(t(update, "order_failed", error=str(e)))
        return ConversationHandler.END

    if status == 503:
        await q.message.reply_text(t(update, "energy_coming_soon"))
        return ConversationHandler.END

    if d["pay_method"] == "balance":
        if status == 402:
            if _mode(ctx) == "trx":
                await q.message.reply_text(
                    t(update, "energy_insufficient_trx",
                      price_usdt=_trim_price(item["price_usdt"])))
            else:
                kb = InlineKeyboardMarkup([[InlineKeyboardButton(
                    t(update, "open_shop"), web_app=WebAppInfo(url=MINI_APP_URL))]])
                await q.message.reply_text(
                    t(update, "energy_insufficient",
                      price_usdt=_trim_price(item["price_usdt"])), reply_markup=kb)
        elif status == 400 and "rate_unavailable" in _err_text(data):
            await q.message.reply_text(t(update, "energy_rate_unavailable"))
        elif status != 200:
            await q.message.reply_text(
                t(update, "order_failed", error=_err_text(data)))
        elif data.get("status") == "success":
            await q.message.reply_text(t(
                update, "energy_balance_success", address=d["receive_address"],
                price_usdt=_trim_price(data["price_usdt"]),
                balance=data["balance_after"]))
        elif data.get("status") == "processing":
            await q.message.reply_text(t(
                update, "energy_balance_processing", address=d["receive_address"],
                price_usdt=_trim_price(data["price_usdt"]),
                balance=data["balance_after"]))
        else:  # failed：已退款
            await q.message.reply_text(t(
                update, "energy_balance_failed",
                balance=data.get("balance_after", "?")))
        return ConversationHandler.END

    # TRX 直付
    if status != 200:
        await q.message.reply_text(t(update, "order_failed", error=_err_text(data)))
        return ConversationHandler.END
    msg = await q.message.reply_text(t(
        update, "energy_trx_instructions", pay_address=data["pay_address"],
        pay_amount=data["pay_amount"], address=d["receive_address"]))
    ctx.application.create_task(_watch_energy_order(
        update, ctx, data["order_id"], msg.message_id, d["receive_address"]))
    return ConversationHandler.END


async def energy_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("energy", None)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(t(update, "cancelled"))
    else:
        await update.message.reply_text(t(update, "cancelled"))
    return ConversationHandler.END


# ---------- 命令菜单（启动时自动配置，免手动 /setcommands） ----------
# 键为 language_code（None = 默认），值为 [(command, description), ...]
COMMANDS = {
    "store": {
        None: [("start", "Open store"), ("trx", "Buy TRX"),
               ("energy", "Rent TRON energy"), ("balance", "My balance"),
               ("orders", "My orders"), ("help", "Help")],
        "en": [("start", "Open store"), ("trx", "Buy TRX"),
               ("energy", "Rent TRON energy"), ("balance", "My balance"),
               ("orders", "My orders"), ("help", "Help")],
        "zh": [("start", "打开商店"), ("trx", "购买 TRX"),
               ("energy", "租波场能量"), ("balance", "查我的余额"),
               ("orders", "查我的订单"), ("help", "帮助")],
        "vi": [("start", "Mở cửa hàng"), ("trx", "Mua TRX"),
               ("energy", "Thuê năng lượng TRON"), ("balance", "Số dư của tôi"),
               ("orders", "Đơn hàng của tôi"), ("help", "Trợ giúp")],
    },
    "trx": {
        None: [("start", "Start / main menu"), ("trx", "Buy TRX"),
               ("energy", "Rent TRON energy"), ("balance", "My balance"),
               ("orders", "My orders"), ("help", "Help")],
        "en": [("start", "Start / main menu"), ("trx", "Buy TRX"),
               ("energy", "Rent TRON energy"), ("balance", "My balance"),
               ("orders", "My orders"), ("help", "Help")],
        "zh": [("start", "开始 / 主菜单"), ("trx", "购买 TRX"),
               ("energy", "租波场能量"), ("balance", "查我的余额"),
               ("orders", "查我的订单"), ("help", "帮助")],
        "vi": [("start", "Bắt đầu / Menu chính"), ("trx", "Mua TRX"),
               ("energy", "Thuê năng lượng TRON"), ("balance", "Số dư của tôi"),
               ("orders", "Đơn hàng của tôi"), ("help", "Trợ giúp")],
    },
}


async def _set_commands(bot, mode: str):
    """按模式设置 Telegram 命令菜单（默认 + zh/vi/en）。失败只记日志，不阻断启动。"""
    for lang, cmds in COMMANDS[mode].items():
        try:
            await bot.set_my_commands(
                [BotCommand(c, d) for c, d in cmds], language_code=lang)
        except Exception as e:
            print(f"set_my_commands({mode}, {lang}) failed: {e}")


async def _on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    print(f"bot error: {ctx.error!r}")
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                "⚠️ Something went wrong, please send /start and try again.\n"
                "出错了，请发 /start 重试。\n"
                "Có lỗi xảy ra, vui lòng gửi /start và thử lại.")
    except Exception:
        pass


def build_application(token: str, mode: str = "store") -> Application:
    """构建机器人 Application。mode="store" 商店机器人（现状不变）；
    mode="trx" 独立 TRX/能量专用机器人（无商店 Mini App）。
    两者共用同一后端、内部余额与订单。"""
    if mode not in ("store", "trx"):
        raise ValueError(f"unknown bot mode: {mode}")

    async def _post_init(app: Application):
        await _set_commands(app.bot, mode)

    # 文案统一 HTML 排版（<b>/<code>），动态值在 t()/_fmt() 里转义
    app = (Application.builder().token(token).post_init(_post_init)
           .defaults(Defaults(parse_mode=ParseMode.HTML)).build())
    app.bot_data["mode"] = mode
    app.add_error_handler(_on_error)
    app.add_handler(ConversationHandler(
        entry_points=[CommandHandler("trx", trx_start),
                      CallbackQueryHandler(trx_start, pattern="^trx_start$")],
        states={
            PKG: [CallbackQueryHandler(trx_package, pattern="^trx_pkg_")],
            CUSTOM: [MessageHandler(filters.TEXT & ~filters.COMMAND,
                                    trx_custom_amount)],
            ADDRESS: [MessageHandler(filters.TEXT & ~filters.COMMAND, trx_address)],
            PAY: [CallbackQueryHandler(trx_pay_method, pattern="^trx_pay_")],
            CONFIRM: [CallbackQueryHandler(trx_confirm,
                                          pattern="^trx_(confirm|back)$")],
        },
        fallbacks=[CommandHandler("cancel", trx_cancel),
                   CallbackQueryHandler(trx_cancel, pattern="^trx_cancel$")],
        allow_reentry=True,
    ))
    app.add_handler(ConversationHandler(
        entry_points=[CommandHandler("energy", energy_start),
                      CallbackQueryHandler(energy_start, pattern="^energy_start$")],
        states={
            E_PKG: [CallbackQueryHandler(energy_package, pattern="^energy_pkg_")],
            E_ADDRESS: [MessageHandler(filters.TEXT & ~filters.COMMAND,
                                       energy_address)],
            E_PAY: [CallbackQueryHandler(energy_pay_method,
                                         pattern="^energy_pay_")],
            E_CONFIRM: [CallbackQueryHandler(energy_confirm,
                                             pattern="^energy_(confirm|back)$")],
        },
        fallbacks=[CommandHandler("cancel", energy_cancel),
                   CallbackQueryHandler(energy_cancel, pattern="^energy_cancel$")],
        allow_reentry=True,
    ))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("orders", orders))
    app.add_handler(CommandHandler("help", help_cmd))
    if mode == "trx":
        # /start 菜单按钮（余额/订单/帮助）走回调，复用同一批 handler
        app.add_handler(CallbackQueryHandler(balance, pattern="^menu_balance$"))
        app.add_handler(CallbackQueryHandler(orders, pattern="^menu_orders$"))
        app.add_handler(CallbackQueryHandler(help_cmd, pattern="^menu_help$"))
    return app


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("请先在 .env 里填 TELEGRAM_BOT_TOKEN（@BotFather 获取）")
    app = build_application(TELEGRAM_BOT_TOKEN, "store")
    print(f"Bot running as @{BOT_USERNAME or '?'} — Mini App: {MINI_APP_URL}")
    app.run_polling()


if __name__ == "__main__":
    main()
