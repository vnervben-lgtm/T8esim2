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
import re
from decimal import Decimal, InvalidOperation, ROUND_DOWN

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
        "help": "❓ <b>帮助</b>\n━━━━━━━━━━━━━━\n/start 打开商店\n/trx 购买 TRX 币\n/energy 租波场能量\n/balance 查内部余额\n/orders 查最近订单\n/flash 能量闪租\n/price 价格表\n/book 地址簿\n/batch 批量下单\n/package 笔数套餐\n/exchange 闪兑 USDT 换 TRX\n/help 帮助\n━━━━━━━━━━━━━━\n💰 充值：USDT-TRC20 转到 Mini App 显示的地址，提交金额+交易哈希，等管理员确认。\n🆘 客服：@eli881125",
        # 独立 TRX/能量专用机器人（mode="trx"）文案
        "welcome_trx": "⚡️ <b>TRX Energy — 租波场能量更便宜</b>\n转 USDT-TRC20 更省，别再烧 TRX！\n\n💸 直接烧 TRX：约 6.5 TRX/次\n🔋 在这里租能量：只要 <b>2.5 TRX</b> 起 — 省 60% 以上！\n━━━━━━━━━━━━━━\n🔋 <b>能量价格表</b>\n• 单笔转账（自动给 131,000，用得少退一部分）：<b>2.5 TRX</b>\n• 65,000 能量 / 1 小时：<b>2.5 TRX</b>\n• 131,000 能量 / 1 小时：<b>4.5 TRX</b>\n📌 对方已有 USDT → 65,000 就够\n📌 对方没有 USDT → 需要 131,000\n━━━━━━━━━━━━━━\n🪙 <b>买 TRX</b>：付 USDT-TRC20，自动发 TRX，价格按实时行情。\n✅ 24/7 自动发货，能量几秒到账\n✅ 无需 KYC、不连钱包、绝不索要助记词\n✅ TRX/USDT 直付，不用先充值\n👇 选择下面的服务\n🆘 客服：@eli881125",
        "help_trx": "❓ <b>常见问题</b>\n━━━━━━━━━━━━━━\n<b>转一次 USDT 需要多少能量？</b>\n对方已有 USDT：65,000 就够。对方没有 USDT：需要 131,000。不确定就选「单笔转账」，自动给 131,000。\n\n<b>能量租到哪个钱包？</b>\n租到你自己发送 USDT 的钱包，不是对方的。填地址时填发送方地址。\n\n<b>能量多久有效？</b>\n1 小时套餐：1 小时内用。单笔转账套餐：当天内有效，用掉后回收。\n\n<b>怎么付款？</b>\n租能量可 TRX 直付或内部余额；买 TRX 可 USDT-TRC20 直付或内部余额。直付请按含全部小数的精确金额在 30 分钟内转账，系统靠金额认单、自动发货。\n\n<b>一点 TRX 都没有怎么办？</b>\n先点「购买 TRX」用 USDT 买一点 TRX，再回来租能量。\n━━━━━━━━━━━━━━\n/start 主菜单 · /trx 买 TRX · /energy 租能量\n/balance 余额 · /orders 订单\n/flash 闪租 · /price 价格 · /book 地址簿\n/batch 批量 · /package 笔数套餐 · /exchange 闪兑\n🆘 客服：@eli881125",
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
        "help": "❓ <b>Help</b>\n━━━━━━━━━━━━━━\n/start open shop\n/trx buy TRX\n/energy rent TRON energy\n/balance check balance\n/orders recent orders\n/flash flash rent energy\n/price price list\n/book address book\n/batch batch order\n/package transfer package\n/exchange flash exchange USDT to TRX\n/help help\n━━━━━━━━━━━━━━\n💰 Top up: USDT-TRC20 to the address shown in the Mini App, submit amount + tx hash, wait for admin confirmation.\n🆘 Support: @eli881125",
        # Dedicated TRX/energy bot (mode="trx") strings
        "welcome_trx": "⚡️ <b>TRX Energy — Cheap TRON Energy Rental</b>\nSend USDT-TRC20 cheaper, stop burning TRX!\n\n💸 Burning TRX directly: ~6.5 TRX per transfer\n🔋 Renting energy here: from only <b>2.5 TRX</b> — save over 60%!\n━━━━━━━━━━━━━━\n🔋 <b>ENERGY PRICE LIST</b>\n• 1 transfer (auto 131,000, partial refund if you use less): <b>2.5 TRX</b>\n• 65,000 Energy / 1 hour: <b>2.5 TRX</b>\n• 131,000 Energy / 1 hour: <b>4.5 TRX</b>\n📌 Recipient already holds USDT → 65,000 is enough\n📌 Recipient has no USDT → you need 131,000\n━━━━━━━━━━━━━━\n🪙 <b>BUY TRX</b>: pay USDT-TRC20, TRX delivered automatically, live market price.\n✅ Automatic 24/7, energy arrives in seconds\n✅ No KYC, no wallet connect, never asks for seed phrase\n✅ Pay direct with TRX/USDT, no top-up needed\n👇 Choose a service below\n🆘 Support: @eli881125",
        "help_trx": "❓ <b>FAQ</b>\n━━━━━━━━━━━━━━\n<b>How much energy for one USDT transfer?</b>\nRecipient already holds USDT: 65,000 is enough. Recipient has no USDT: you need 131,000. Not sure? Choose \"1 transfer\" — it auto-gives 131,000.\n\n<b>Which wallet receives the energy?</b>\nYour own wallet that sends the USDT, not the recipient. Enter the sender address.\n\n<b>How long is energy valid?</b>\n1-hour packages: use within 1 hour. 1-transfer package: valid today, reclaimed after use.\n\n<b>How do I pay?</b>\nRent energy: TRX direct or internal balance. Buy TRX: USDT-TRC20 direct or internal balance. For direct payment, send the EXACT amount with all decimals within 30 minutes — we match by amount and deliver automatically.\n\n<b>I have no TRX at all?</b>\nTap \"Buy TRX\" first and buy some TRX with USDT, then come back to rent energy.\n━━━━━━━━━━━━━━\n/start main menu · /trx buy TRX · /energy rent energy\n/balance · /orders\n/flash · /price · /book address book\n/batch · /package transfer package · /exchange flash exchange\n🆘 Support: @eli881125",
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
        "help": "❓ <b>Trợ giúp</b>\n━━━━━━━━━━━━━━\n/start mở cửa hàng\n/trx mua TRX\n/energy thuê năng lượng TRON\n/balance xem số dư\n/orders đơn gần đây\n/flash thuê nhanh\n/price bảng giá\n/book sổ địa chỉ\n/batch đặt hàng loạt\n/package gói lượt chuyển\n/exchange đổi nhanh USDT sang TRX\n/help trợ giúp\n━━━━━━━━━━━━━━\n💰 Nạp tiền: USDT-TRC20 đến địa chỉ trong Mini App, gửi số tiền + mã giao dịch, chờ quản trị viên xác nhận.\n🆘 Hỗ trợ: @eli881125",
        # Bot TRX/năng lượng riêng (mode="trx")
        "welcome_trx": "⚡️ <b>TRX Energy — Thuê Năng Lượng Giá Rẻ</b>\nChuyển USDT-TRC20 rẻ hơn, không đốt TRX!\n\n💸 Đốt TRX trực tiếp: ~6.5 TRX/lần chuyển\n🔋 Thuê năng lượng tại đây: chỉ từ <b>2.5 TRX</b> — tiết kiệm hơn 60%!\n━━━━━━━━━━━━━━\n🔋 <b>BẢNG GIÁ NĂNG LƯỢNG</b>\n• 1 lần chuyển (tự động cấp 131.000, dùng ít hoàn một phần): <b>2.5 TRX</b>\n• 65.000 Energy / 1 giờ: <b>2.5 TRX</b>\n• 131.000 Energy / 1 giờ: <b>4.5 TRX</b>\n📌 Người nhận đã có USDT → 65.000 là đủ\n📌 Người nhận chưa có USDT → cần 131.000\n━━━━━━━━━━━━━━\n🪙 <b>MUA TRX</b>: trả USDT-TRC20, nhận TRX tự động, giá cập nhật theo thị trường.\n✅ Tự động 24/7, năng lượng về trong vài giây\n✅ Không KYC, không kết nối ví, không bao giờ hỏi seed phrase\n✅ Trả trực tiếp bằng TRX/USDT, không cần nạp trước\n👇 Chọn dịch vụ bên dưới\n🆘 Hỗ trợ: @eli881125",
        "help_trx": "❓ <b>Câu hỏi thường gặp</b>\n━━━━━━━━━━━━━━\n<b>Chuyển 1 lần USDT cần bao nhiêu năng lượng?</b>\nNgười nhận đã có USDT: 65.000 là đủ. Người nhận chưa có USDT: cần 131.000. Không chắc thì chọn \"1 lần chuyển\" — tự động cấp 131.000.\n\n<b>Năng lượng về ví nào?</b>\nVề ví của bạn dùng để gửi USDT, không phải ví người nhận. Khi điền địa chỉ hãy điền địa chỉ ví gửi.\n\n<b>Năng lượng có hiệu lực bao lâu?</b>\nGói 1 giờ: dùng trong 1 giờ. Gói 1 lần chuyển: hiệu lực trong hôm nay, dùng xong sẽ thu hồi.\n\n<b>Thanh toán thế nào?</b>\nThuê năng lượng: trả TRX trực tiếp hoặc số dư nội bộ. Mua TRX: trả USDT-TRC20 trực tiếp hoặc số dư nội bộ. Khi trả trực tiếp, hãy chuyển ĐÚNG số tiền gồm mọi số thập phân trong 30 phút — hệ thống nhận đơn theo số tiền và giao tự động.\n\n<b>Chưa có TRX nào thì sao?</b>\nNhấn \"Mua TRX\" trước, dùng USDT mua ít TRX rồi quay lại thuê năng lượng.\n━━━━━━━━━━━━━━\n/start menu chính · /trx mua TRX · /energy thuê năng lượng\n/balance số dư · /orders đơn hàng\n/flash thuê nhanh · /price bảng giá · /book sổ địa chỉ\n/batch đặt hàng loạt · /package gói lượt chuyển · /exchange đổi nhanh\n🆘 Hỗ trợ: @eli881125",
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

# ---------- Batch 1 新功能文案（闪租/价格/地址簿/发地址下单）----------
I18N["zh"].update({
    "btn_flash": "🚀 能量闪租",
    "btn_price": "📈 价格",
    "btn_book": "📒 地址簿",
    "flash_page": "🚀 <b>能量闪租 — 不用点按钮，转账就发能量</b>\n━━━━━━━━━━━━━━\n1️⃣ 用你<b>自己的钱包</b>转精确金额 TRX 到闪租地址\n2️⃣ 系统自动认单，几秒内委托能量\n3️⃣ 能量发到<b>付款的钱包</b>，直接转 USDT\n━━━━━━━━━━━━━━\n💰 <b>档位（金额必须精确）</b>\n• 转 <b>{tier1} TRX</b> → 单笔转账能量（131,000，对方无 U 也够）\n• 转 <b>{tier2} TRX</b> → 131,000 能量 / 1 小时\n\n📥 闪租地址（点按复制）：\n<code>{address}</code>\n━━━━━━━━━━━━━━\n⚠️ 必须用自己的钱包付（TronLink/Trust Wallet 等），<b>不要从交易所转</b>——能量会发到付款地址，交易所转的能量归交易所。\n⚠️ 金额不对不会自动发货，请按档位精确转账。\n🆘 客服：@eli881125",
    "flash_disabled": "🚀 <b>能量闪租暂未开通</b>，请先用 /energy 租能量。\n🆘 客服：@eli881125",
    "price_page": "📈 <b>当前价格</b>\n━━━━━━━━━━━━━━\n🔋 <b>租能量</b>（直接烧 TRX 约 6.5 TRX/次，租只要）：\n• ⚡️ 单笔转账：<b>{transfer} TRX</b>\n• 🔋 65,000 能量/1小时：<b>{p65} TRX</b>\n• 🔋 131,000 能量/1小时：<b>{p131} TRX</b>\n🚀 闪租同价：转 {transfer} / {p131} TRX 到闪租地址自动发能量（/flash 看地址）\n━━━━━━━━━━━━━━\n🪙 <b>买 TRX</b>：付 USDT-TRC20，价格按实时行情，下单确认页显示最终报价。{rate_part}\n👇 /energy 租能量 · /trx 买 TRX · /flash 闪租",
    "price_rate_part": "\n💱 当前汇率：1 TRX ≈ <b>{rate} USDT</b>",
    "book_title": "📒 <b>地址簿</b>（{count}/{cap}）\n━━━━━━━━━━━━━━\n点一个地址快速下单 👇\n💡 也可以直接把波场地址发给我下单。",
    "book_empty": "📒 <b>地址簿是空的</b>（0/{cap}）\n━━━━━━━━━━━━━━\n存下常用钱包地址，下次点一下就能租能量/买 TRX，不用再粘贴。\n💡 也可以直接把波场地址发给我下单。",
    "book_add_btn": "➕ 添加地址",
    "book_add_prompt": "➕ <b>添加地址</b>\n请输入波场地址（T 开头 34 位），可带标签，例：\n<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx wallet1</code>\n不带标签自动编 a/b/c…",
    "book_added": "✅ <b>已存入地址簿</b>\n📒 标签：<b>{label}</b>\n<code>{address}</code>\n发 /book 随时快速下单。",
    "book_deleted": "🗑 已删除地址簿条目 <b>{label}</b>。",
    "book_full": "⚠️ 地址簿已满（上限 {cap} 个），先删掉不用的再添加。",
    "book_dup": "⚠️ 这个地址已经在地址簿里了。",
    "book_label_dup": "⚠️ 标签已被占用，换一个标签或不带标签自动编号。",
    "book_invalid_label": "⚠️ 标签须为 1-16 位字母/数字/_/-，请重新输入地址（可不带标签）：",
    "book_not_found": "⚠️ 这个地址簿条目不存在了，发 /book 刷新。",
    "book_action": "📒 <b>{label}</b>\n<code>{address}</code>\n━━━━━━━━━━━━━━\n要对这个地址做什么？👇",
    "book_rent": "🔋 给它租能量",
    "book_buy": "🪙 给它买 TRX",
    "book_delete": "🗑 删除",
    "book_save": "📒 存入地址簿",
    "addr_action": "📍 <b>{address}</b>\n━━━━━━━━━━━━━━\n要对这个地址做什么？👇\n🔋 租能量：能量发到这个钱包（发送 USDT 的钱包）\n🪙 买 TRX：TRX 发到这个钱包",
    "addr_invalid": "⚠️ 这个地址看起来像波场地址，但校验和不对，可能是复制少了字符。请核对后重新发送完整地址（T 开头 34 位）。",
})
I18N["en"].update({
    "btn_flash": "🚀 Flash Rent",
    "btn_price": "📈 Prices",
    "btn_book": "📒 Address Book",
    "flash_page": "🚀 <b>Flash Rent — no buttons, just transfer TRX</b>\n━━━━━━━━━━━━━━\n1️⃣ Send the exact TRX amount from <b>your own wallet</b> to the flash address\n2️⃣ We match it automatically and delegate energy in seconds\n3️⃣ Energy goes to <b>the paying wallet</b> — send your USDT right away\n━━━━━━━━━━━━━━\n💰 <b>Tiers (exact amount required)</b>\n• Send <b>{tier1} TRX</b> → 1-transfer energy (131,000, enough even if recipient has no USDT)\n• Send <b>{tier2} TRX</b> → 131,000 Energy / 1 hour\n\n📥 Flash address (tap to copy):\n<code>{address}</code>\n━━━━━━━━━━━━━━\n⚠️ Pay from your OWN wallet (TronLink/Trust Wallet etc.), <b>NOT from an exchange</b> — energy goes to the paying address, so exchange payments give energy to the exchange.\n⚠️ Wrong amount cannot be delivered automatically. Send the exact tier amount.\n🆘 Support: @eli881125",
    "flash_disabled": "🚀 <b>Flash rent is not available yet.</b> Please use /energy meanwhile.\n🆘 Support: @eli881125",
    "price_page": "📈 <b>Current prices</b>\n━━━━━━━━━━━━━━\n🔋 <b>Rent energy</b> (burning TRX costs ~6.5 TRX/transfer, renting costs):\n• ⚡️ 1 transfer: <b>{transfer} TRX</b>\n• 🔋 65,000 Energy/1h: <b>{p65} TRX</b>\n• 🔋 131,000 Energy/1h: <b>{p131} TRX</b>\n🚀 Flash rent, same price: send {transfer} / {p131} TRX to the flash address (see /flash)\n━━━━━━━━━━━━━━\n🪙 <b>Buy TRX</b>: pay USDT-TRC20, live market price, final quote on the confirm screen.{rate_part}\n👇 /energy rent · /trx buy · /flash flash rent",
    "price_rate_part": "\n💱 Rate now: 1 TRX ≈ <b>{rate} USDT</b>",
    "book_title": "📒 <b>Address book</b> ({count}/{cap})\n━━━━━━━━━━━━━━\nTap an address to order fast 👇\n💡 You can also just send me a Tron address to order.",
    "book_empty": "📒 <b>Your address book is empty</b> (0/{cap})\n━━━━━━━━━━━━━━\nSave your usual wallets and order in one tap next time — no pasting.\n💡 You can also just send me a Tron address to order.",
    "book_add_btn": "➕ Add address",
    "book_add_prompt": "➕ <b>Add address</b>\nSend a Tron address (starts with T, 34 chars), optional label, e.g.:\n<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx wallet1</code>\nNo label = auto a/b/c…",
    "book_added": "✅ <b>Saved to address book</b>\n📒 Label: <b>{label}</b>\n<code>{address}</code>\nSend /book anytime to order fast.",
    "book_deleted": "🗑 Deleted address book entry <b>{label}</b>.",
    "book_full": "⚠️ Address book is full (max {cap}). Delete unused ones first.",
    "book_dup": "⚠️ This address is already in your address book.",
    "book_label_dup": "⚠️ That label is taken. Use another label, or none for auto-numbering.",
    "book_invalid_label": "⚠️ Label must be 1-16 chars of letters/digits/_/-. Send the address again (label optional):",
    "book_not_found": "⚠️ That entry no longer exists. Send /book to refresh.",
    "book_action": "📒 <b>{label}</b>\n<code>{address}</code>\n━━━━━━━━━━━━━━\nWhat do you want to do with this address? 👇",
    "book_rent": "🔋 Rent energy here",
    "book_buy": "🪙 Buy TRX here",
    "book_delete": "🗑 Delete",
    "book_save": "📒 Save to address book",
    "addr_action": "📍 <b>{address}</b>\n━━━━━━━━━━━━━━\nWhat do you want to do with this address? 👇\n🔋 Rent energy: energy goes to this wallet (your USDT-sending wallet)\n🪙 Buy TRX: TRX is sent to this wallet",
    "addr_invalid": "⚠️ That looks like a Tron address but the checksum is wrong — maybe a character is missing. Please check and send the full address again (starts with T, 34 chars).",
})
I18N["vi"].update({
    "btn_flash": "🚀 Thuê Nhanh",
    "btn_price": "📈 Bảng Giá",
    "btn_book": "📒 Sổ Địa Chỉ",
    "flash_page": "🚀 <b>Thuê Nhanh — không cần bấm nút, chuyển TRX là có năng lượng</b>\n━━━━━━━━━━━━━━\n1️⃣ Chuyển đúng số TRX từ <b>ví của bạn</b> đến địa chỉ thuê nhanh\n2️⃣ Hệ thống tự nhận đơn, ủy quyền năng lượng trong vài giây\n3️⃣ Năng lượng về <b>ví đã thanh toán</b> — chuyển USDT ngay\n━━━━━━━━━━━━━━\n💰 <b>Mức giá (phải chuyển đúng số)</b>\n• Chuyển <b>{tier1} TRX</b> → năng lượng 1 lần chuyển (131.000, người nhận chưa có USDT vẫn đủ)\n• Chuyển <b>{tier2} TRX</b> → 131.000 Energy / 1 giờ\n\n📥 Địa chỉ thuê nhanh (nhấn để copy):\n<code>{address}</code>\n━━━━━━━━━━━━━━\n⚠️ Trả từ ví CỦA BẠN (TronLink/Trust Wallet...), <b>KHÔNG chuyển từ sàn</b> — năng lượng về địa chỉ thanh toán, chuyển từ sàn thì năng lượng thuộc về sàn.\n⚠️ Sai số tiền sẽ không giao tự động được. Hãy chuyển đúng mức giá.\n🆘 Hỗ trợ: @eli881125",
    "flash_disabled": "🚀 <b>Thuê nhanh chưa mở.</b> Bạn dùng /energy trước nhé.\n🆘 Hỗ trợ: @eli881125",
    "price_page": "📈 <b>Bảng giá hiện tại</b>\n━━━━━━━━━━━━━━\n🔋 <b>Thuê năng lượng</b> (đốt TRX tốn ~6.5 TRX/lần, thuê chỉ):\n• ⚡️ 1 lần chuyển: <b>{transfer} TRX</b>\n• 🔋 65.000 Energy/1h: <b>{p65} TRX</b>\n• 🔋 131.000 Energy/1h: <b>{p131} TRX</b>\n🚀 Thuê nhanh cùng giá: chuyển {transfer} / {p131} TRX đến địa chỉ thuê nhanh (xem /flash)\n━━━━━━━━━━━━━━\n🪙 <b>Mua TRX</b>: trả USDT-TRC20, giá theo thị trường, báo giá cuối ở màn hình xác nhận.{rate_part}\n👇 /energy thuê · /trx mua · /flash thuê nhanh",
    "price_rate_part": "\n💱 Tỷ giá hiện tại: 1 TRX ≈ <b>{rate} USDT</b>",
    "book_title": "📒 <b>Sổ địa chỉ</b> ({count}/{cap})\n━━━━━━━━━━━━━━\nNhấn một địa chỉ để đặt nhanh 👇\n💡 Bạn cũng có thể gửi thẳng địa chỉ Tron cho tôi để đặt hàng.",
    "book_empty": "📒 <b>Sổ địa chỉ đang trống</b> (0/{cap})\n━━━━━━━━━━━━━━\nLưu ví thường dùng để lần sau đặt hàng một chạm, không cần dán lại.\n💡 Bạn cũng có thể gửi thẳng địa chỉ Tron cho tôi để đặt hàng.",
    "book_add_btn": "➕ Thêm địa chỉ",
    "book_add_prompt": "➕ <b>Thêm địa chỉ</b>\nGửi địa chỉ Tron (bắt đầu bằng T, 34 ký tự), có thể kèm nhãn, ví dụ:\n<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx wallet1</code>\nKhông nhãn = tự đánh a/b/c…",
    "book_added": "✅ <b>Đã lưu vào sổ địa chỉ</b>\n📒 Nhãn: <b>{label}</b>\n<code>{address}</code>\nGửi /book bất cứ lúc nào để đặt nhanh.",
    "book_deleted": "🗑 Đã xóa mục sổ địa chỉ <b>{label}</b>.",
    "book_full": "⚠️ Sổ địa chỉ đã đầy (tối đa {cap}). Hãy xóa bớt mục không dùng trước.",
    "book_dup": "⚠️ Địa chỉ này đã có trong sổ địa chỉ rồi.",
    "book_label_dup": "⚠️ Nhãn này đã được dùng. Hãy dùng nhãn khác, hoặc không nhãn để tự đánh số.",
    "book_invalid_label": "⚠️ Nhãn phải gồm 1-16 ký tự chữ/số/_/-. Gửi lại địa chỉ (nhãn tùy chọn):",
    "book_not_found": "⚠️ Mục này không còn tồn tại. Gửi /book để làm mới.",
    "book_action": "📒 <b>{label}</b>\n<code>{address}</code>\n━━━━━━━━━━━━━━\nBạn muốn làm gì với địa chỉ này? 👇",
    "book_rent": "🔋 Thuê năng lượng cho ví này",
    "book_buy": "🪙 Mua TRX cho ví này",
    "book_delete": "🗑 Xóa",
    "book_save": "📒 Lưu vào sổ địa chỉ",
    "addr_action": "📍 <b>{address}</b>\n━━━━━━━━━━━━━━\nBạn muốn làm gì với địa chỉ này? 👇\n🔋 Thuê năng lượng: năng lượng về ví này (ví gửi USDT của bạn)\n🪙 Mua TRX: TRX gửi đến ví này",
    "addr_invalid": "⚠️ Địa chỉ này trông giống địa chỉ Tron nhưng sai checksum — có thể thiếu ký tự. Vui lòng kiểm tra và gửi lại địa chỉ đầy đủ (bắt đầu bằng T, 34 ký tự).",
})


def _lang(update: Update) -> str:
    code = (update.effective_user.language_code or "").lower()
    if code.startswith("zh"):
        return "zh"
    if code.startswith("vi"):
        return "vi"
    return "en"


class SafeHtml(str):
    """已转义/已排版的 HTML 片段（如 t() 的返回值）：填入外层文案时不再二次转义，
    否则复合文案里的 <b>/<code> 会变成 &lt;b&gt; 显示成乱码。"""


def _fmt(lang: str, key: str, **kw) -> SafeHtml:
    """文案含 HTML 标签（parse_mode=HTML），所有动态值先转义再填入，
    防止用户名/地址/错误信息里的 <>& 破坏排版或注入标签；
    SafeHtml 片段（t() 拼好的子文案）原样填入。"""
    return SafeHtml(I18N[lang][key].format(
        **{k: v if isinstance(v, SafeHtml) else html.escape(str(v))
           for k, v in kw.items()}))


def t(update: Update, key: str, **kw) -> str:
    return _fmt(_lang(update), key, **kw)


def _headers(user: Update):
    return {"X-Internal-Token": INTERNAL_TOKEN,
            "X-Telegram-Id": str(user.effective_user.id),
            "X-Telegram-Username": user.effective_user.username or "",
            "X-Telegram-Language": user.effective_user.language_code or ""}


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
            [InlineKeyboardButton(t(update, "btn_flash"),
                                  callback_data="menu_flash"),
             InlineKeyboardButton(t(update, "rent_energy"),
                                  callback_data="energy_start")],
            [InlineKeyboardButton(t(update, "buy_trx"), callback_data="trx_start"),
             InlineKeyboardButton(t(update, "btn_exchange"),
                                  callback_data="menu_exchange")],
            [InlineKeyboardButton(t(update, "btn_package"),
                                  callback_data="menu_package"),
             InlineKeyboardButton(t(update, "btn_price"),
                                  callback_data="menu_price"),
             InlineKeyboardButton(t(update, "btn_book"),
                                  callback_data="menu_book")],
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


async def trx_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                    keep_preset: bool = False):
    ctx.user_data.pop("trx", None)
    if not keep_preset:  # 普通入口清掉旧预填；地址簿/发地址入口保留
        ctx.user_data.pop("preset_address", None)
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
    preset = ctx.user_data.pop("preset_address", None)
    if preset:  # 地址簿/发地址预填：跳过地址输入直接报价
        ctx.user_data["trx"]["to_address"] = preset
        return await _trx_quote_and_show(update, ctx, q.message)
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
    preset = ctx.user_data.pop("preset_address", None)
    if preset:
        ctx.user_data["trx"]["to_address"] = preset
        return await _trx_quote_and_show(update, ctx, update.message)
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
    return await _trx_quote_and_show(update, ctx, update.message)


async def _trx_quote_and_show(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                              message):
    d = ctx.user_data["trx"]
    address = d["to_address"]
    try:
        status, data = await _api(update, "POST", "/api/trx/quote",
                                  {"coin_amount": d["coin_amount"],
                                   "to_address": address})
    except Exception as e:
        await message.reply_text(t(update, "quote_failed", error=str(e)))
        return ConversationHandler.END
    if status != 200:
        await message.reply_text(
            t(update, "quote_failed", error=_err_text(data)))
        return ConversationHandler.END
    d["sell_price"] = data["sell_price"]
    return await _show_quote(update, ctx, message)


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
    ctx.user_data.pop("preset_address", None)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(t(update, "cancelled"))
    else:
        await update.message.reply_text(t(update, "cancelled"))
    return ConversationHandler.END


# ---------- /energy 租能量流程 ----------
def _trim_price(s: str) -> str:
    return s.rstrip("0").rstrip(".") if "." in s else s


async def energy_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                       keep_preset: bool = False):
    ctx.user_data.pop("energy", None)
    if not keep_preset:
        ctx.user_data.pop("preset_address", None)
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
    preset = ctx.user_data.pop("preset_address", None)
    if preset:  # 地址簿/发地址预填：跳过地址输入直接报价
        ctx.user_data["energy"]["receive_address"] = preset
        return await _energy_show_quote(update, ctx, q.message)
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
    ctx.user_data.pop("preset_address", None)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(t(update, "cancelled"))
    else:
        await update.message.reply_text(t(update, "cancelled"))
    return ConversationHandler.END


# ---------- Batch 1：闪租 / 价格 / 地址簿 / 发地址下单 ----------
BOOK_ADD = 10  # 地址簿添加对话状态


def _short_addr(address: str) -> str:
    return f"{address[:6]}…{address[-4:]}" if len(address) > 12 else address


async def flash_page(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    try:
        status, data = await _api(update, "GET", "/api/flash/info")
    except Exception as e:
        await update.effective_message.reply_text(
            t(update, "query_failed", error=str(e)))
        return
    if status != 200 or not data.get("enabled"):
        await update.effective_message.reply_text(t(update, "flash_disabled"))
        return
    tiers = {x["product"]: x["amount_trx"] for x in data.get("tiers", [])}
    await update.effective_message.reply_text(t(
        update, "flash_page",
        tier1=_trim_price(tiers.get("transfer", "2.5")),
        tier2=_trim_price(tiers.get("131k", "4.5")),
        address=data.get("address", "")))


async def price_page(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    try:
        status, data = await _api(update, "GET", "/api/energy/products")
    except Exception as e:
        await update.effective_message.reply_text(
            t(update, "query_failed", error=str(e)))
        return
    if status == 503:
        await update.effective_message.reply_text(t(update, "energy_coming_soon"))
        return
    if status != 200:
        await update.effective_message.reply_text(
            t(update, "query_failed", error=_err_text(data)))
        return
    items = {i["product"]: i for i in data.get("items", [])}
    rate = data.get("trx_usdt_rate")
    rate_part = (t(update, "price_rate_part", rate=_trim_price(rate))
                 if rate else "")
    await update.effective_message.reply_text(t(
        update, "price_page",
        transfer=_trim_price(items.get("transfer", {}).get("price_trx", "2.5")),
        p65=_trim_price(items.get("65k", {}).get("price_trx", "2.5")),
        p131=_trim_price(items.get("131k", {}).get("price_trx", "4.5")),
        rate_part=rate_part))


def _fmt_amount(s, places: str = "0.01") -> str:
    """金额展示：向下取整到指定位（与后端发币量口径一致，绝不夸大）后去尾零。"""
    try:
        d = Decimal(str(s)).quantize(Decimal(places), rounding=ROUND_DOWN)
    except (InvalidOperation, ValueError):
        return str(s)
    return _trim_price(format(d, "f"))


async def exchange_page(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """闪兑页：实时汇率/手续费/示例/专用地址（走后端 info，机器人不写死）。"""
    if update.callback_query:
        await update.callback_query.answer()
    try:
        status, data = await _api(update, "GET", "/api/flash-exchange/info")
    except Exception as e:
        await update.effective_message.reply_text(
            t(update, "query_failed", error=str(e)))
        return
    if status != 200:
        await update.effective_message.reply_text(
            t(update, "query_failed", error=_err_text(data)))
        return
    if not data.get("enabled"):
        await update.effective_message.reply_text(t(update, "exchange_disabled"))
        return
    fee = _trim_price(data.get("fee_pct", "8"))
    min_usdt = _trim_price(data.get("min_usdt", "10"))
    max_usdt = _trim_price(data.get("max_usdt", "5000"))
    if not data.get("rate"):
        await update.effective_message.reply_text(t(
            update, "exchange_page_no_rate", fee=fee, min=min_usdt,
            max=max_usdt, address=data.get("address", "")))
        return
    examples = SafeHtml("\n".join(
        t(update, "exchange_example_line",
          usdt=_trim_price(ex["usdt"]), trx=_fmt_amount(ex["trx"]))
        for ex in data.get("examples", [])))
    await update.effective_message.reply_text(t(
        update, "exchange_page", rate=_trim_price(data["rate"]), fee=fee,
        per_usdt=_fmt_amount(data.get("per_usdt_trx", "0"), "0.0001"),
        examples=examples, address=data.get("address", ""),
        min=min_usdt, max=max_usdt))


_NUMBER_RE = re.compile(r"^\d{1,6}(\.\d{1,6})?$")


def parse_estimate_number(text: str):
    """纯数字消息 -> Decimal（1-100000）；非数字/超范围返回 None（不回复）。"""
    text = (text or "").strip()
    if not _NUMBER_RE.match(text):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if Decimal(1) <= value <= Decimal(100000) else None


async def _estimate(update: Update, amount: Decimal):
    """数字估算器：发一个数字估算闪兑能换多少 TRX（后端同一公式）。"""
    try:
        status, data = await _api(
            update, "GET", f"/api/flash-exchange/estimate?amount={amount}")
    except Exception as e:
        await update.message.reply_text(t(update, "query_failed", error=str(e)))
        return
    if status != 200:
        await update.message.reply_text(
            t(update, "query_failed", error=_err_text(data)))
        return
    if not data.get("trx"):
        await update.message.reply_text(t(update, "estimate_rate_unavailable"))
        return
    notes = []
    if data.get("below_min"):
        notes.append(t(update, "estimate_below_min",
                       min=_trim_price(data.get("min_usdt", "10"))))
    if data.get("above_max"):
        notes.append(t(update, "estimate_above_max",
                       max=_trim_price(data.get("max_usdt", "5000"))))
    if data.get("enabled"):
        notes.append(t(update, "estimate_howto",
                       address=data.get("address", "")))
    else:
        notes.append(t(update, "estimate_disabled_note"))
    trx = Decimal(data["trx"])
    await update.message.reply_text(t(
        update, "estimate_result",
        usdt=_trim_price(data["usdt"]),
        trx=_fmt_amount(trx, "0.01" if trx >= 10 else "0.0001"),
        rate=_trim_price(data["rate"]),
        fee=_trim_price(data.get("fee_pct", "8")),
        note_part=SafeHtml("".join(notes))))


async def _book_items(update: Update):
    status, data = await _api(update, "GET", "/api/address-book")
    if status != 200:
        return None, data
    return data.get("items", []), data


async def book_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                    answer: bool = True):
    if update.callback_query and answer:
        await update.callback_query.answer()
    try:
        items, data = await _book_items(update)
    except Exception as e:
        await update.effective_message.reply_text(
            t(update, "query_failed", error=str(e)))
        return
    if items is None:
        await update.effective_message.reply_text(
            t(update, "query_failed", error=_err_text(data)))
        return
    cap = data.get("cap", 20)
    rows = [[InlineKeyboardButton(
        f"📒 {i['label']} · {_short_addr(i['address'])}",
        callback_data=f"book_open_{i['id']}")] for i in items]
    rows.append([InlineKeyboardButton(t(update, "book_add_btn"),
                                      callback_data="book_add")])
    text = (t(update, "book_title", count=len(items), cap=cap) if items
            else t(update, "book_empty", cap=cap))
    await update.effective_message.reply_text(
        text, reply_markup=InlineKeyboardMarkup(rows))


async def book_open(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    entry_id = int(q.data.removeprefix("book_open_"))
    try:
        items, _ = await _book_items(update)
    except Exception as e:
        await q.message.reply_text(t(update, "query_failed", error=str(e)))
        return
    entry = next((i for i in (items or []) if i["id"] == entry_id), None)
    if not entry:
        await q.message.reply_text(t(update, "book_not_found"))
        return
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(t(update, "book_rent"),
                              callback_data=f"book_rent_{entry_id}"),
         InlineKeyboardButton(t(update, "book_buy"),
                              callback_data=f"book_buy_{entry_id}")],
        [InlineKeyboardButton(t(update, "book_delete"),
                              callback_data=f"book_del_{entry_id}"),
         InlineKeyboardButton(t(update, "btn_book"),
                              callback_data="menu_book")],
    ])
    await q.message.reply_text(
        t(update, "book_action", label=entry["label"],
          address=entry["address"]), reply_markup=kb)


async def book_delete(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    entry_id = int(q.data.removeprefix("book_del_"))
    try:
        items, _ = await _book_items(update)
        entry = next((i for i in (items or []) if i["id"] == entry_id), None)
        status, data = await _api(update, "DELETE",
                                  f"/api/address-book/{entry_id}")
    except Exception as e:
        await q.message.reply_text(t(update, "query_failed", error=str(e)))
        return
    if status != 200:
        await q.message.reply_text(t(update, "book_not_found"))
        return
    await q.message.reply_text(t(
        update, "book_deleted",
        label=entry["label"] if entry else str(entry_id)))
    await book_list(update, ctx, answer=False)


async def _book_save(update: Update, address: str, label: str = ""):
    """存地址簿并回复结果。返回 True=已存，False=失败（已回复原因）。"""
    try:
        status, data = await _api(update, "POST", "/api/address-book",
                                  {"address": address, "label": label})
    except Exception as e:
        await update.effective_message.reply_text(
            t(update, "query_failed", error=str(e)))
        return False
    if status == 200:
        await update.effective_message.reply_text(t(
            update, "book_added", label=data["label"], address=data["address"]))
        return True
    err = _err_text(data)
    if "duplicate_address" in err:
        key, kw = "book_dup", {}
    elif "duplicate_label" in err:
        key, kw = "book_label_dup", {}
    elif "invalid_label" in err:
        key, kw = "book_invalid_label", {}
    elif "full" in err:
        key, kw = "book_full", {"cap": 20}
    elif "invalid_address" in err:
        key, kw = "addr_invalid", {}
    else:
        await update.effective_message.reply_text(
            t(update, "query_failed", error=err))
        return False
    await update.effective_message.reply_text(t(update, key, **kw))
    return False


async def act_save(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    address = q.data.removeprefix("act_save_")
    if valid_tron_address(address):
        await _book_save(update, address)


async def book_add_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.message.reply_text(t(update, "book_add_prompt"),
                               reply_markup=_cancel_kb(update, "book"))
    return BOOK_ADD


async def book_add_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    parts = (update.message.text or "").strip().split()
    if not parts or not valid_tron_address(parts[0]):
        await update.message.reply_text(t(update, "addr_invalid"),
                                        reply_markup=_cancel_kb(update, "book"))
        return BOOK_ADD
    label = parts[1] if len(parts) > 1 else ""
    if label and not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", label):
        await update.message.reply_text(t(update, "book_invalid_label"),
                                        reply_markup=_cancel_kb(update, "book"))
        return BOOK_ADD
    await _book_save(update, parts[0], label)
    return ConversationHandler.END


async def book_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(t(update, "cancelled"))
    else:
        await update.message.reply_text(t(update, "cancelled"))
    return ConversationHandler.END


async def _preset_from_callback(update: Update, data: str, prefixes):
    """act_*/book_* 回调 -> 预填地址。act 带完整地址；book 带条目 id 查后端。"""
    for prefix in prefixes:
        if not data.startswith(prefix):
            continue
        rest = data[len(prefix):]
        if prefix.startswith("act_"):
            return rest if valid_tron_address(rest) else None
        try:
            items, _ = await _book_items(update)
        except Exception:
            return None
        entry = next((i for i in (items or []) if str(i["id"]) == rest), None)
        return entry["address"] if entry else None
    return None


async def trx_start_preset(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    address = await _preset_from_callback(
        update, update.callback_query.data, ("act_trx_", "book_buy_"))
    if not address:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(
            t(update, "book_not_found"))
        return ConversationHandler.END
    ctx.user_data["preset_address"] = address
    return await trx_start(update, ctx, keep_preset=True)


async def energy_start_preset(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    address = await _preset_from_callback(
        update, update.callback_query.data, ("act_energy_", "book_rent_"))
    if not address:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(
            t(update, "book_not_found"))
        return ConversationHandler.END
    ctx.user_data["preset_address"] = address
    return await energy_start(update, ctx, keep_preset=True)


_ADDR_LIKE_RE = re.compile(r"^T[1-9A-HJ-NP-Za-km-z]{30,40}$")


async def address_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """直接发波场地址 -> 下单菜单（注册在所有对话/命令之后，对话内输入优先）。
    地址像但校验和不对 -> 温和提示；其他文本不回复，避免刷屏。"""
    text = (update.message.text or "").strip()
    if "\n" in text:  # 多行 = 批量下单
        valid, invalid, dup = parse_batch_message(text)
        if len(valid) > BATCH_MAX:
            await update.message.reply_text(
                t(update, "batch_too_many", count=len(valid)))
        elif len(valid) >= 2:
            await _batch_menu(update, ctx, valid, invalid, dup)
        elif len(valid) == 1 and not invalid:
            pass  # 单地址带空行，走下面单地址逻辑
        else:
            await update.message.reply_text(t(update, "batch_help"))
        if len(valid) != 1 or invalid:
            return
        text = valid[0]
    if _SHORTHAND_RE.match(text.lower()):
        await _shorthand(update, ctx, text.lower())
        return
    if valid_tron_address(text):
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(t(update, "book_rent"),
                                  callback_data=f"act_energy_{text}"),
             InlineKeyboardButton(t(update, "book_buy"),
                                  callback_data=f"act_trx_{text}")],
            [InlineKeyboardButton(t(update, "book_save"),
                                  callback_data=f"act_save_{text}")],
        ])
        await update.message.reply_text(
            t(update, "addr_action", address=text), reply_markup=kb)
    elif _ADDR_LIKE_RE.match(text):
        await update.message.reply_text(t(update, "addr_invalid"))
    else:
        amount = parse_estimate_number(text)
        if amount is not None:  # 纯数字 = 闪兑估算（简写/地址/批量已先匹配）
            await _estimate(update, amount)



# ---------- Batch 2 文案（批量下单 / 笔数套餐 / 地址簿简写）----------
I18N["zh"].update({
    "btn_package": "🔁 笔数套餐",
    "batch_help": "📦 <b>批量下单</b>\n━━━━━━━━━━━━━━\n一次给多个钱包租能量：把地址<b>一行一个</b>发给我（2-20 个），例：\n<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n<code>Tyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy</code>\n然后选套餐和付款方式，一次付清、逐个发货。\n💡 地址簿简写：存了地址后发 <code>a2</code> = 给标签 a 的地址下 2 笔单笔能量（余额付）。",
    "batch_menu": "📦 <b>批量下单</b>：共 <b>{count}</b> 个地址{extra}\n━━━━━━━━━━━━━━\n选择套餐（单价 × {count}）👇",
    "batch_invalid_part": "\n⚠️ {n} 行不是有效地址，已跳过",
    "batch_dup_part": "\n⚠️ {n} 个重复地址，已去重",
    "batch_too_many": "⚠️ 一批最多 20 个地址，你发了 {count} 个。请拆成多批发送。",
    "batch_pay_menu": "📦 <b>批量确认</b>\n━━━━━━━━━━━━━━\n🔋 套餐：<b>{product}</b> × {count}\n💵 总价：<b>{total_trx} TRX</b>{usdt_part}\n━━━━━━━━━━━━━━\n请选择付款方式 👇",
    "batch_pay_balance": "💰 内部余额（{total_usdt} USDT）",
    "batch_pay_trx": "⚡ TRX 直付（{total_trx} TRX）",
    "batch_result": "📦 <b>批量结果</b>（成功 {ok}/{count}）\n━━━━━━━━━━━━━━\n{lines}{refunded_part}",
    "batch_refunded_part": "\n💵 失败部分已退回内部余额：<b>{refunded} USDT</b>",
    "batch_failed_paid_part": "\n⚠️ 失败部分已收款，款项不会丢失，请联系客服 @eli881125 处理。",
    "batch_insufficient": "⚠️ <b>内部余额不足</b>（需 <b>{need} USDT</b>，现有 <b>{balance} USDT</b>）\n请改用 TRX 直付，或联系客服 @eli881125 充值余额。",
    "batch_instructions": "⚡ <b>批量 TRX 直付</b>（{count} 个地址）\n━━━━━━━━━━━━━━\n⏰ 请在 <b>30 分钟</b>内转账，超时订单失效。\n\n📥 收款地址（点按复制）：\n<code>{pay_address}</code>\n\n💰 转账金额（点按复制，必须一分不差）：\n<code>{pay_amount}</code> TRX\n━━━━━━━━━━━━━━\n⚠️ 金额必须与上面<b>完全一致</b>（含全部小数），系统靠金额认单。\n✅ 到账后逐个自动发货，我会在这里通知结果，请勿重复转账。",
    "batch_received": "✅ <b>已收到付款</b>，正在逐个委托能量，请稍候…",
    "batch_expired": "⌛ <b>批量订单已过期</b>（30 分钟未收到付款）\n请重新发送地址下单，<b>不要</b>再向旧订单金额转账。",
    "batch_timeout": "⏳ 批量订单仍在处理中，请稍后用 /orders 查看，或联系客服 @eli881125。",
    "shorthand_result": "⚡️ <b>简写下单完成</b>：标签 <b>{label}</b> × {count} 笔（成功 {ok}/{count}）\n<code>{address}</code>\n💵 实付：<b>{total_usdt} USDT</b>，内部余额剩余：<b>{balance} USDT</b>{refunded_part}",
    "shorthand_insufficient": "⚠️ <b>内部余额不足</b>：标签 <b>{label}</b> × {count} 笔需 <b>{need} USDT</b>，现有 <b>{balance} USDT</b>。\n请先充值余额（联系客服 @eli881125），或用 /energy 单笔下单改 TRX 直付。",
    "shorthand_not_found": "⚠️ 地址簿里没有这个标签。发 /book 查看标签，简写格式如 <code>a2</code>（标签 a 下 2 笔）。",
    "shorthand_count_cap": "⚠️ 简写一次最多 20 笔。发 /batch 看批量下单说明。",
    "package_intro": "🔁 <b>笔数套餐 — 绑定地址，自动补能量</b>\n━━━━━━━━━━━━━━\n把常用发送钱包绑上套餐，机器人会<b>定期检查</b>钱包能量，不足一次转账时<b>自动补 1 笔</b>，不用每次手动租。\n💰 每笔只要 <b>{price} TRX</b>（单租 2.5 TRX）\n📌 说明：定期检查补给，不是实时到账；每次补给扣 1 笔；能量有效期按供应商规则。\n━━━━━━━━━━━━━━\n{list_part}",
    "package_none": "你还没有套餐，点下面绑定第一个地址 👇",
    "package_list_header": "你的套餐（点开管理）👇",
    "package_btn_new": "➕ 绑定新地址",
    "package_choose_address": "🔁 <b>绑定地址</b>\n从地址簿选一个，或直接把波场地址发给我（你发送 USDT 的钱包）：",
    "package_size_menu": "🔁 <b>选择套餐笔数</b>\n📥 绑定地址：\n<code>{address}</code>\n💰 每笔 <b>{price} TRX</b>，同地址再买自动合并剩余笔数。\n选择笔数 👇",
    "package_size_btn": "🔁 {size} 笔 — {total} TRX",
    "package_pay_menu": "🔁 <b>套餐确认</b>\n━━━━━━━━━━━━━━\n📥 绑定地址：\n<code>{address}</code>\n🔁 笔数：<b>{size} 笔</b>\n💵 总价：<b>{total_trx} TRX</b>{usdt_part}\n━━━━━━━━━━━━━━\n请选择付款方式 👇",
    "package_pay_balance": "💰 内部余额（{total_usdt} USDT）",
    "package_pay_trx": "⚡ TRX 直付（{total_trx} TRX）",
    "package_insufficient": "⚠️ <b>内部余额不足</b>（需 <b>{need} USDT</b>，现有 <b>{balance} USDT</b>）\n请改用 TRX 直付，或联系客服 @eli881125 充值余额。",
    "package_success": "✅ <b>套餐已生效！</b>\n━━━━━━━━━━━━━━\n📥 绑定地址：\n<code>{address}</code>\n🔁 剩余笔数：<b>{remaining}</b>（共 {total} 笔）\n机器人会定期检查能量并自动补给。发 /package 管理套餐。",
    "package_instructions": "⚡ <b>套餐 TRX 直付</b>（{size} 笔）\n━━━━━━━━━━━━━━\n⏰ 请在 <b>30 分钟</b>内转账，超时订单失效。\n\n📥 收款地址（点按复制）：\n<code>{pay_address}</code>\n\n💰 转账金额（点按复制，必须一分不差）：\n<code>{pay_amount}</code> TRX\n━━━━━━━━━━━━━━\n⚠️ 金额必须与上面<b>完全一致</b>（含全部小数），系统靠金额认单。\n✅ 到账后套餐自动生效，我会在这里通知你，请勿重复转账。",
    "package_done_watch": "✅ <b>套餐已生效！</b>\n绑定地址 <code>{address}</code> 现在起自动补能量。发 /package 查看剩余笔数。",
    "package_detail": "🔁 <b>套餐详情</b>\n━━━━━━━━━━━━━━\n📥 绑定地址：\n<code>{address}</code>\n🔁 剩余：<b>{remaining}</b> / 共 {total} 笔\n📌 状态：<b>{status}</b>",
    "package_status_active": "✅ 自动补能量中",
    "package_status_paused": "⏸ 已暂停",
    "package_status_exhausted": "⌛ 已用完",
    "package_status_unbound": "🔓 已解绑（剩余笔数保留，不退现金）",
    "package_btn_more": "➕ 续买笔数",
    "package_btn_pause": "⏸ 暂停",
    "package_btn_resume": "▶️ 恢复",
    "package_btn_unbind": "🔓 解绑",
    "package_btn_list": "⬅️ 套餐列表",
    "package_paused": "⏸ 已暂停自动补能量，剩余笔数保留。",
    "package_resumed": "▶️ 已恢复自动补能量。",
    "package_unbound": "🔓 已解绑，停止自动补能量。剩余笔数保留在该地址上（不退现金），同地址再买套餐可继续用。",
    "package_not_found": "⚠️ 这个套餐不存在了，发 /package 刷新。",
})
I18N["en"].update({
    "btn_package": "🔁 Package",
    "batch_help": "📦 <b>Batch order</b>\n━━━━━━━━━━━━━━\nRent energy for many wallets at once: send addresses <b>one per line</b> (2-20), e.g.:\n<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n<code>Tyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy</code>\nThen choose package and payment — pay once, delivered one by one.\n💡 Address book shorthand: send <code>a2</code> = 2 one-transfer orders for label a (balance payment).",
    "batch_menu": "📦 <b>Batch order</b>: <b>{count}</b> addresses{extra}\n━━━━━━━━━━━━━━\nChoose a package (unit price × {count}) 👇",
    "batch_invalid_part": "\n⚠️ {n} line(s) not valid addresses, skipped",
    "batch_dup_part": "\n⚠️ {n} duplicate address(es), removed",
    "batch_too_many": "⚠️ Max 20 addresses per batch, you sent {count}. Please split into smaller batches.",
    "batch_pay_menu": "📦 <b>Batch confirm</b>\n━━━━━━━━━━━━━━\n🔋 Package: <b>{product}</b> × {count}\n💵 Total: <b>{total_trx} TRX</b>{usdt_part}\n━━━━━━━━━━━━━━\nChoose payment method 👇",
    "batch_pay_balance": "💰 Balance ({total_usdt} USDT)",
    "batch_pay_trx": "⚡ Pay TRX ({total_trx} TRX)",
    "batch_result": "📦 <b>Batch result</b> (success {ok}/{count})\n━━━━━━━━━━━━━━\n{lines}{refunded_part}",
    "batch_refunded_part": "\n💵 Failed part refunded to balance: <b>{refunded} USDT</b>",
    "batch_failed_paid_part": "\n⚠️ Failed part was paid — funds are safe, contact support @eli881125.",
    "batch_insufficient": "⚠️ <b>Insufficient balance</b> (need <b>{need} USDT</b>, have <b>{balance} USDT</b>)\nPay TRX directly instead, or contact support @eli881125 to top up.",
    "batch_instructions": "⚡ <b>Batch pay TRX</b> ({count} addresses)\n━━━━━━━━━━━━━━\n⏰ Send within <b>30 minutes</b> — after that the order expires.\n\n📥 Pay to (tap to copy):\n<code>{pay_address}</code>\n\n💰 Exact amount (tap to copy, must match to the last decimal):\n<code>{pay_amount}</code> TRX\n━━━━━━━━━━━━━━\n⚠️ The amount must be <b>EXACTLY</b> as shown (all decimals) — we match by amount.\n✅ After payment, energy is delivered to each address automatically. I will notify you here. Do not pay twice.",
    "batch_received": "✅ <b>Payment received</b>, delegating energy one by one…",
    "batch_expired": "⌛ <b>Batch order expired</b> (no payment within 30 minutes)\nSend the addresses again to reorder, and do <b>not</b> pay the old amount.",
    "batch_timeout": "⏳ Batch order still processing. Check /orders later or contact support @eli881125.",
    "shorthand_result": "⚡️ <b>Shorthand done</b>: label <b>{label}</b> × {count} (success {ok}/{count})\n<code>{address}</code>\n💵 Paid: <b>{total_usdt} USDT</b>, balance left: <b>{balance} USDT</b>{refunded_part}",
    "shorthand_insufficient": "⚠️ <b>Insufficient balance</b>: label <b>{label}</b> × {count} needs <b>{need} USDT</b>, you have <b>{balance} USDT</b>.\nTop up first (contact support @eli881125), or use /energy and pay TRX directly.",
    "shorthand_not_found": "⚠️ No such label in your address book. Send /book to see labels; shorthand looks like <code>a2</code> (label a, 2 orders).",
    "shorthand_count_cap": "⚠️ Shorthand max 20 at a time. Send /batch for batch ordering.",
    "package_intro": "🔁 <b>Transfer package — bind a wallet, auto-refill energy</b>\n━━━━━━━━━━━━━━\nBind your usual sending wallet and the bot <b>checks its energy periodically</b>, automatically topping up <b>1 transfer</b> when it runs low — no manual renting each time.\n💰 Only <b>{price} TRX</b> per transfer (single rent is 2.5 TRX)\n📌 Note: periodic checks, not instant; each top-up uses 1 transfer; energy validity follows supplier rules.\n━━━━━━━━━━━━━━\n{list_part}",
    "package_none": "You have no package yet. Bind your first address below 👇",
    "package_list_header": "Your packages (tap to manage) 👇",
    "package_btn_new": "➕ Bind new address",
    "package_choose_address": "🔁 <b>Bind address</b>\nPick from your address book, or send me a Tron address (your USDT-sending wallet):",
    "package_size_menu": "🔁 <b>Choose package size</b>\n📥 Bound address:\n<code>{address}</code>\n💰 <b>{price} TRX</b> per transfer; buying more for the same address merges remaining transfers.\nChoose size 👇",
    "package_size_btn": "🔁 {size} transfers — {total} TRX",
    "package_pay_menu": "🔁 <b>Package confirm</b>\n━━━━━━━━━━━━━━\n📥 Bound address:\n<code>{address}</code>\n🔁 Transfers: <b>{size}</b>\n💵 Total: <b>{total_trx} TRX</b>{usdt_part}\n━━━━━━━━━━━━━━\nChoose payment method 👇",
    "package_pay_balance": "💰 Balance ({total_usdt} USDT)",
    "package_pay_trx": "⚡ Pay TRX ({total_trx} TRX)",
    "package_insufficient": "⚠️ <b>Insufficient balance</b> (need <b>{need} USDT</b>, have <b>{balance} USDT</b>)\nPay TRX directly instead, or contact support @eli881125 to top up.",
    "package_success": "✅ <b>Package active!</b>\n━━━━━━━━━━━━━━\n📥 Bound address:\n<code>{address}</code>\n🔁 Remaining: <b>{remaining}</b> (total {total})\nThe bot will check energy periodically and refill automatically. Send /package to manage.",
    "package_instructions": "⚡ <b>Package pay TRX</b> ({size} transfers)\n━━━━━━━━━━━━━━\n⏰ Send within <b>30 minutes</b> — after that the order expires.\n\n📥 Pay to (tap to copy):\n<code>{pay_address}</code>\n\n💰 Exact amount (tap to copy, must match to the last decimal):\n<code>{pay_amount}</code> TRX\n━━━━━━━━━━━━━━\n⚠️ The amount must be <b>EXACTLY</b> as shown (all decimals) — we match by amount.\n✅ After payment the package activates automatically. I will notify you here. Do not pay twice.",
    "package_done_watch": "✅ <b>Package active!</b>\nBound address <code>{address}</code> now gets auto-refill. Send /package to check remaining transfers.",
    "package_detail": "🔁 <b>Package detail</b>\n━━━━━━━━━━━━━━\n📥 Bound address:\n<code>{address}</code>\n🔁 Remaining: <b>{remaining}</b> / total {total}\n📌 Status: <b>{status}</b>",
    "package_status_active": "✅ Auto-refill on",
    "package_status_paused": "⏸ Paused",
    "package_status_exhausted": "⌛ Used up",
    "package_status_unbound": "🔓 Unbound (remaining kept, no cash refund)",
    "package_btn_more": "➕ Buy more",
    "package_btn_pause": "⏸ Pause",
    "package_btn_resume": "▶️ Resume",
    "package_btn_unbind": "🔓 Unbind",
    "package_btn_list": "⬅️ Package list",
    "package_paused": "⏸ Auto-refill paused; remaining transfers kept.",
    "package_resumed": "▶️ Auto-refill resumed.",
    "package_unbound": "🔓 Unbound — auto-refill stopped. Remaining transfers stay on this address (no cash refund); buy a package for the same address to use them again.",
    "package_not_found": "⚠️ That package no longer exists. Send /package to refresh.",
})
I18N["vi"].update({
    "btn_package": "🔁 Gói Lượt Chuyển",
    "batch_help": "📦 <b>Đặt hàng loạt</b>\n━━━━━━━━━━━━━━\nThuê năng lượng cho nhiều ví cùng lúc: gửi địa chỉ <b>mỗi dòng một địa chỉ</b> (2-20), ví dụ:\n<code>Txxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</code>\n<code>Tyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy</code>\nRồi chọn gói và thanh toán — trả một lần, giao từng địa chỉ.\n💡 Viết tắt sổ địa chỉ: gửi <code>a2</code> = đặt 2 lần chuyển cho nhãn a (trả bằng số dư).",
    "batch_menu": "📦 <b>Đặt hàng loạt</b>: <b>{count}</b> địa chỉ{extra}\n━━━━━━━━━━━━━━\nChọn gói (đơn giá × {count}) 👇",
    "batch_invalid_part": "\n⚠️ {n} dòng không phải địa chỉ hợp lệ, đã bỏ qua",
    "batch_dup_part": "\n⚠️ {n} địa chỉ trùng, đã loại bỏ",
    "batch_too_many": "⚠️ Mỗi loạt tối đa 20 địa chỉ, bạn gửi {count}. Hãy chia nhỏ ra gửi.",
    "batch_pay_menu": "📦 <b>Xác nhận loạt</b>\n━━━━━━━━━━━━━━\n🔋 Gói: <b>{product}</b> × {count}\n💵 Tổng: <b>{total_trx} TRX</b>{usdt_part}\n━━━━━━━━━━━━━━\nChọn phương thức thanh toán 👇",
    "batch_pay_balance": "💰 Số dư ({total_usdt} USDT)",
    "batch_pay_trx": "⚡ Trả TRX ({total_trx} TRX)",
    "batch_result": "📦 <b>Kết quả loạt</b> (thành công {ok}/{count})\n━━━━━━━━━━━━━━\n{lines}{refunded_part}",
    "batch_refunded_part": "\n💵 Phần thất bại đã hoàn về số dư: <b>{refunded} USDT</b>",
    "batch_failed_paid_part": "\n⚠️ Phần thất bại đã thanh toán — tiền an toàn, liên hệ hỗ trợ @eli881125.",
    "batch_insufficient": "⚠️ <b>Số dư không đủ</b> (cần <b>{need} USDT</b>, có <b>{balance} USDT</b>)\nHãy trả TRX trực tiếp, hoặc liên hệ hỗ trợ @eli881125 để nạp số dư.",
    "batch_instructions": "⚡ <b>Trả TRX cho loạt</b> ({count} địa chỉ)\n━━━━━━━━━━━━━━\n⏰ Chuyển trong <b>30 phút</b> — quá hạn đơn hết hiệu lực.\n\n📥 Địa chỉ nhận (nhấn để copy):\n<code>{pay_address}</code>\n\n💰 Số tiền chính xác (nhấn để copy, khớp từng số thập phân):\n<code>{pay_amount}</code> TRX\n━━━━━━━━━━━━━━\n⚠️ Số tiền phải <b>ĐÚNG</b> như trên (gồm mọi số thập phân) — hệ thống nhận đơn theo số tiền.\n✅ Khi nhận được tiền, năng lượng giao tự động từng địa chỉ. Tôi sẽ thông báo tại đây. Đừng chuyển hai lần.",
    "batch_received": "✅ <b>Đã nhận thanh toán</b>, đang ủy quyền năng lượng từng địa chỉ…",
    "batch_expired": "⌛ <b>Đơn loạt đã hết hạn</b> (không thanh toán trong 30 phút)\nGửi lại địa chỉ để đặt lại, <b>đừng</b> chuyển theo số tiền cũ.",
    "batch_timeout": "⏳ Đơn loạt vẫn đang xử lý. Kiểm tra /orders sau hoặc liên hệ hỗ trợ @eli881125.",
    "shorthand_result": "⚡️ <b>Đặt viết tắt xong</b>: nhãn <b>{label}</b> × {count} (thành công {ok}/{count})\n<code>{address}</code>\n💵 Đã trả: <b>{total_usdt} USDT</b>, số dư còn: <b>{balance} USDT</b>{refunded_part}",
    "shorthand_insufficient": "⚠️ <b>Số dư không đủ</b>: nhãn <b>{label}</b> × {count} cần <b>{need} USDT</b>, bạn có <b>{balance} USDT</b>.\nHãy nạp số dư trước (liên hệ hỗ trợ @eli881125), hoặc dùng /energy và trả TRX trực tiếp.",
    "shorthand_not_found": "⚠️ Sổ địa chỉ không có nhãn này. Gửi /book để xem nhãn; viết tắt như <code>a2</code> (nhãn a, 2 đơn).",
    "shorthand_count_cap": "⚠️ Viết tắt tối đa 20 lần một lúc. Gửi /batch để xem đặt hàng loạt.",
    "package_intro": "🔁 <b>Gói lượt chuyển — gắn ví, tự động bù năng lượng</b>\n━━━━━━━━━━━━━━\nGắn ví gửi thường dùng, bot sẽ <b>kiểm tra năng lượng định kỳ</b> và tự động bù <b>1 lần chuyển</b> khi sắp hết — không cần thuê thủ công mỗi lần.\n💰 Chỉ <b>{price} TRX</b>/lần chuyển (thuê lẻ 2.5 TRX)\n📌 Lưu ý: kiểm tra định kỳ, không phải tức thì; mỗi lần bù trừ 1 lượt; thời hạn năng lượng theo quy định nhà cung cấp.\n━━━━━━━━━━━━━━\n{list_part}",
    "package_none": "Bạn chưa có gói nào. Gắn địa chỉ đầu tiên bên dưới 👇",
    "package_list_header": "Gói của bạn (nhấn để quản lý) 👇",
    "package_btn_new": "➕ Gắn địa chỉ mới",
    "package_choose_address": "🔁 <b>Gắn địa chỉ</b>\nChọn từ sổ địa chỉ, hoặc gửi địa chỉ Tron cho tôi (ví gửi USDT của bạn):",
    "package_size_menu": "🔁 <b>Chọn số lượt</b>\n📥 Địa chỉ gắn:\n<code>{address}</code>\n💰 <b>{price} TRX</b>/lượt; mua thêm cho cùng địa chỉ sẽ cộng dồn lượt còn lại.\nChọn số lượt 👇",
    "package_size_btn": "🔁 {size} lượt — {total} TRX",
    "package_pay_menu": "🔁 <b>Xác nhận gói</b>\n━━━━━━━━━━━━━━\n📥 Địa chỉ gắn:\n<code>{address}</code>\n🔁 Số lượt: <b>{size}</b>\n💵 Tổng: <b>{total_trx} TRX</b>{usdt_part}\n━━━━━━━━━━━━━━\nChọn phương thức thanh toán 👇",
    "package_pay_balance": "💰 Số dư ({total_usdt} USDT)",
    "package_pay_trx": "⚡ Trả TRX ({total_trx} TRX)",
    "package_insufficient": "⚠️ <b>Số dư không đủ</b> (cần <b>{need} USDT</b>, có <b>{balance} USDT</b>)\nHãy trả TRX trực tiếp, hoặc liên hệ hỗ trợ @eli881125 để nạp số dư.",
    "package_success": "✅ <b>Gói đã kích hoạt!</b>\n━━━━━━━━━━━━━━\n📥 Địa chỉ gắn:\n<code>{address}</code>\n🔁 Còn lại: <b>{remaining}</b> (tổng {total})\nBot sẽ kiểm tra năng lượng định kỳ và tự động bù. Gửi /package để quản lý.",
    "package_instructions": "⚡ <b>Trả TRX mua gói</b> ({size} lượt)\n━━━━━━━━━━━━━━\n⏰ Chuyển trong <b>30 phút</b> — quá hạn đơn hết hiệu lực.\n\n📥 Địa chỉ nhận (nhấn để copy):\n<code>{pay_address}</code>\n\n💰 Số tiền chính xác (nhấn để copy, khớp từng số thập phân):\n<code>{pay_amount}</code> TRX\n━━━━━━━━━━━━━━\n⚠️ Số tiền phải <b>ĐÚNG</b> như trên (gồm mọi số thập phân) — hệ thống nhận đơn theo số tiền.\n✅ Khi nhận được tiền, gói tự động kích hoạt. Tôi sẽ thông báo tại đây. Đừng chuyển hai lần.",
    "package_done_watch": "✅ <b>Gói đã kích hoạt!</b>\nĐịa chỉ gắn <code>{address}</code> từ nay được tự động bù năng lượng. Gửi /package để xem lượt còn lại.",
    "package_detail": "🔁 <b>Chi tiết gói</b>\n━━━━━━━━━━━━━━\n📥 Địa chỉ gắn:\n<code>{address}</code>\n🔁 Còn lại: <b>{remaining}</b> / tổng {total}\n📌 Trạng thái: <b>{status}</b>",
    "package_status_active": "✅ Đang tự động bù",
    "package_status_paused": "⏸ Đã tạm dừng",
    "package_status_exhausted": "⌛ Đã hết",
    "package_status_unbound": "🔓 Đã gỡ gắn (lượt còn lại giữ nguyên, không hoàn tiền mặt)",
    "package_btn_more": "➕ Mua thêm lượt",
    "package_btn_pause": "⏸ Tạm dừng",
    "package_btn_resume": "▶️ Tiếp tục",
    "package_btn_unbind": "🔓 Gỡ gắn",
    "package_btn_list": "⬅️ Danh sách gói",
    "package_paused": "⏸ Đã tạm dừng tự động bù; lượt còn lại giữ nguyên.",
    "package_resumed": "▶️ Đã tiếp tục tự động bù.",
    "package_unbound": "🔓 Đã gỡ gắn — dừng tự động bù. Lượt còn lại giữ trên địa chỉ này (không hoàn tiền mặt); mua gói cho cùng địa chỉ để dùng tiếp.",
    "package_not_found": "⚠️ Gói này không còn tồn tại. Gửi /package để làm mới.",
})


# ---------- 闪兑 USDT->TRX 文案 ----------
I18N["zh"].update({
    "btn_exchange": "💱 闪兑 TRX",
    "exchange_page": "💱 <b>闪兑 · USDT 换 TRX</b>\n━━━━━━━━━━━━━━\n实时参考价：1 TRX ≈ <b>{rate} U</b>\n手续费：<b>{fee}%</b>\n扣完手续费：1 U ≈ <b>{per_usdt} TRX</b>\n\n{examples}\n━━━━━━━━━━━━━━\n把 USDT（TRC20）转到下面的地址，TRX 会自动打回你的转出地址：\n<code>{address}</code>\n最低 <b>{min} U</b>，单笔最高 <b>{max} U</b>\n\n⚠️ 请用自己的钱包转，<b>不要从交易所直接提币</b>（TRX 会回到交易所的地址）。\n⚠️ 以上是按实时汇率的估算，实际到账以转账确认时为准。闪兑不走店铺余额。\n\n💡 直接发一个数字（比如 88），我帮你估算能换多少 TRX。",
    "exchange_page_no_rate": "💱 <b>闪兑 · USDT 换 TRX</b>\n━━━━━━━━━━━━━━\n⚠️ 暂时拿不到实时汇率，价格稍后更新，请过几分钟再看。\n手续费：<b>{fee}%</b>，最低 <b>{min} U</b>，单笔最高 <b>{max} U</b>\n\n闪兑地址（点按复制）：\n<code>{address}</code>\n⚠️ 请用自己的钱包转，<b>不要从交易所直接提币</b>（TRX 会回到交易所的地址）。\n⚠️ 实际到账按转账确认时的汇率计算。闪兑不走店铺余额。\n🆘 客服：@eli881125",
    "exchange_example_line": "转 {usdt} U ≈ <b>{trx} TRX</b>",
    "exchange_disabled": "💱 <b>闪兑即将上线</b>，敬请期待！\n先用 /trx 买 TRX 也可以。\n🆘 客服：@eli881125",
    "estimate_result": "💱 <b>闪兑估算</b>\n━━━━━━━━━━━━━━\n<b>{usdt} USDT</b> ≈ <b>{trx} TRX</b>\n（汇率 1 TRX ≈ {rate} U，手续费 {fee}%）{note_part}",
    "estimate_below_min": "\n⚠️ 闪兑最低 <b>{min} U</b>，低于最低额不会自动发货，请转够最低额。",
    "estimate_above_max": "\n⚠️ 单笔最高 <b>{max} U</b>，超过请分几笔转。",
    "estimate_howto": "\n━━━━━━━━━━━━━━\n把 USDT（TRC20）转到闪兑地址，TRX 自动打回转出地址：\n<code>{address}</code>\n⚠️ 请用自己的钱包转，不要从交易所提币。",
    "estimate_disabled_note": "\n💱 闪兑即将上线，先用 /trx 买 TRX。",
    "estimate_rate_unavailable": "💱 暂时拿不到实时汇率，估算不了，请稍后再发数字试试。",
})
I18N["en"].update({
    "btn_exchange": "💱 Flash Exchange",
    "exchange_page": "💱 <b>Flash Exchange · USDT to TRX</b>\n━━━━━━━━━━━━━━\nLive reference rate: 1 TRX ≈ <b>{rate} USDT</b>\nFee: <b>{fee}%</b>\nAfter fee: 1 USDT ≈ <b>{per_usdt} TRX</b>\n\n{examples}\n━━━━━━━━━━━━━━\nSend USDT (TRC20) to the address below and TRX is sent back to your sending address automatically:\n<code>{address}</code>\nMinimum <b>{min} USDT</b>, maximum <b>{max} USDT</b> per transfer\n\n⚠️ Send from your OWN wallet, <b>NOT directly from an exchange</b> (TRX would go back to the exchange address).\n⚠️ Estimates use the live rate; the actual amount is based on the rate when your transfer confirms. Flash exchange does not use store balance.\n\n💡 Send me a number (e.g. 88) and I will estimate how much TRX you get.",
    "exchange_page_no_rate": "💱 <b>Flash Exchange · USDT to TRX</b>\n━━━━━━━━━━━━━━\n⚠️ Live rate is temporarily unavailable — please check again in a few minutes.\nFee: <b>{fee}%</b>, minimum <b>{min} USDT</b>, maximum <b>{max} USDT</b> per transfer\n\nFlash exchange address (tap to copy):\n<code>{address}</code>\n⚠️ Send from your OWN wallet, <b>NOT directly from an exchange</b> (TRX would go back to the exchange address).\n⚠️ Actual amount uses the rate when your transfer confirms. Flash exchange does not use store balance.\n🆘 Support: @eli881125",
    "exchange_example_line": "Send {usdt} USDT ≈ <b>{trx} TRX</b>",
    "exchange_disabled": "💱 <b>Flash exchange is coming soon!</b>\nMeanwhile you can buy TRX with /trx.\n🆘 Support: @eli881125",
    "estimate_result": "💱 <b>Flash exchange estimate</b>\n━━━━━━━━━━━━━━\n<b>{usdt} USDT</b> ≈ <b>{trx} TRX</b>\n(rate 1 TRX ≈ {rate} USDT, fee {fee}%){note_part}",
    "estimate_below_min": "\n⚠️ Minimum is <b>{min} USDT</b> — below that it will not be exchanged automatically. Please send at least the minimum.",
    "estimate_above_max": "\n⚠️ Maximum is <b>{max} USDT</b> per transfer — please split larger amounts.",
    "estimate_howto": "\n━━━━━━━━━━━━━━\nSend USDT (TRC20) to the flash exchange address and TRX comes back to your sending address automatically:\n<code>{address}</code>\n⚠️ Send from your own wallet, not from an exchange.",
    "estimate_disabled_note": "\n💱 Flash exchange is coming soon — buy TRX with /trx meanwhile.",
    "estimate_rate_unavailable": "💱 Live rate is temporarily unavailable, cannot estimate right now. Please send the number again later.",
})
I18N["vi"].update({
    "btn_exchange": "💱 Đổi nhanh TRX",
    "exchange_page": "💱 <b>Đổi nhanh · USDT sang TRX</b>\n━━━━━━━━━━━━━━\nTỷ giá tham khảo trực tiếp: 1 TRX ≈ <b>{rate} USDT</b>\nPhí: <b>{fee}%</b>\nSau phí: 1 USDT ≈ <b>{per_usdt} TRX</b>\n\n{examples}\n━━━━━━━━━━━━━━\nChuyển USDT (TRC20) đến địa chỉ bên dưới, TRX sẽ tự động gửi về địa chỉ ví bạn đã chuyển:\n<code>{address}</code>\nTối thiểu <b>{min} USDT</b>, tối đa <b>{max} USDT</b> mỗi lần\n\n⚠️ Hãy chuyển từ ví của CHÍNH BẠN, <b>KHÔNG rút trực tiếp từ sàn</b> (TRX sẽ về địa chỉ của sàn).\n⚠️ Số trên là ước tính theo tỷ giá trực tiếp; số thực nhận tính theo tỷ giá khi giao dịch xác nhận. Đổi nhanh không qua số dư cửa hàng.\n\n💡 Gửi cho tôi một con số (ví dụ 88), tôi sẽ ước tính bạn nhận được bao nhiêu TRX.",
    "exchange_page_no_rate": "💱 <b>Đổi nhanh · USDT sang TRX</b>\n━━━━━━━━━━━━━━\n⚠️ Tạm thời chưa lấy được tỷ giá trực tiếp — vui lòng xem lại sau vài phút.\nPhí: <b>{fee}%</b>, tối thiểu <b>{min} USDT</b>, tối đa <b>{max} USDT</b> mỗi lần\n\nĐịa chỉ đổi nhanh (nhấn để copy):\n<code>{address}</code>\n⚠️ Hãy chuyển từ ví của CHÍNH BẠN, <b>KHÔNG rút trực tiếp từ sàn</b> (TRX sẽ về địa chỉ của sàn).\n⚠️ Số thực nhận tính theo tỷ giá khi giao dịch xác nhận. Đổi nhanh không qua số dư cửa hàng.\n🆘 Hỗ trợ: @eli881125",
    "exchange_example_line": "Chuyển {usdt} USDT ≈ <b>{trx} TRX</b>",
    "exchange_disabled": "💱 <b>Đổi nhanh sắp ra mắt!</b>\nTrong lúc chờ, bạn có thể mua TRX bằng /trx.\n🆘 Hỗ trợ: @eli881125",
    "estimate_result": "💱 <b>Ước tính đổi nhanh</b>\n━━━━━━━━━━━━━━\n<b>{usdt} USDT</b> ≈ <b>{trx} TRX</b>\n(tỷ giá 1 TRX ≈ {rate} USDT, phí {fee}%){note_part}",
    "estimate_below_min": "\n⚠️ Tối thiểu <b>{min} USDT</b> — dưới mức này sẽ không tự động đổi. Vui lòng chuyển đủ mức tối thiểu.",
    "estimate_above_max": "\n⚠️ Tối đa <b>{max} USDT</b> mỗi lần — số lớn hơn hãy chia nhỏ ra chuyển.",
    "estimate_howto": "\n━━━━━━━━━━━━━━\nChuyển USDT (TRC20) đến địa chỉ đổi nhanh, TRX sẽ tự động về địa chỉ ví bạn đã chuyển:\n<code>{address}</code>\n⚠️ Hãy chuyển từ ví của bạn, không phải từ sàn.",
    "estimate_disabled_note": "\n💱 Đổi nhanh sắp ra mắt — trong lúc chờ hãy mua TRX bằng /trx.",
    "estimate_rate_unavailable": "💱 Tạm thời chưa lấy được tỷ giá trực tiếp, chưa ước tính được. Vui lòng gửi lại con số sau nhé.",
})


# ---------- Batch 2：批量下单 / 简写 / 笔数套餐 ----------
BATCH_MAX = 20
_SHORTHAND_RE = re.compile(r"^([a-z][0-9]?)([0-9]{1,2})$")
P_MENU, P_ADDR, P_SIZE, P_PAY = range(20, 24)


def parse_batch_message(text: str):
    """多行地址解析 -> (valid去重, invalid行, dup数)。"""
    valid, invalid, seen, dup = [], [], set(), 0
    for line in (text or "").splitlines():
        a = line.strip()
        if not a:
            continue
        if not valid_tron_address(a):
            invalid.append(a)
        elif a in seen:
            dup += 1
        else:
            seen.add(a)
            valid.append(a)
    return valid, invalid, dup


def _batch_result_text(update: Update, results: list, refunded_part: str = ""):
    esc = lambda v: html.escape(str(v))  # noqa: E731
    lines = []
    ok = 0
    for r in results:
        good = r["status"] in ("success", "processing")
        ok += 1 if good else 0
        lines.append(f"{'✅' if good else '❌'} <code>{esc(_short_addr(r['address']))}</code>"
                     f"｜{esc(r['status'])}")
    return t(update, "batch_result", ok=ok, count=len(results),
             lines=SafeHtml("\n".join(lines)), refunded_part=refunded_part)


async def batch_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    await update.effective_message.reply_text(t(update, "batch_help"))


async def _batch_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                      valid: list, invalid: list, dup: int):
    try:
        status, data = await _api(update, "GET", "/api/energy/products")
    except Exception as e:
        await update.message.reply_text(t(update, "quote_failed", error=str(e)))
        return
    if status == 503:
        await update.message.reply_text(t(update, "energy_coming_soon"))
        return
    if status != 200:
        await update.message.reply_text(
            t(update, "quote_failed", error=_err_text(data)))
        return
    products = {i["product"]: i for i in data.get("items", [])}
    ctx.user_data["batch"] = {"addresses": valid, "products": products}
    extra = ""
    if invalid:
        extra += t(update, "batch_invalid_part", n=len(invalid))
    if dup:
        extra += t(update, "batch_dup_part", n=dup)
    rows = []
    for code in ENERGY_PRODUCTS:
        if code not in products:
            continue
        unit = Decimal(products[code]["price_trx"])
        total = _trim_price(str((unit * len(valid)).quantize(
            Decimal("0.000001"))))
        rows.append([InlineKeyboardButton(
            f"{t(update, f'energy_name_{code}')} — "
            f"{_trim_price(products[code]['price_trx'])} × {len(valid)} "
            f"= {total} TRX",
            callback_data=f"batch_pkg_{code}")])
    rows.append([InlineKeyboardButton(t(update, "cancel"),
                                      callback_data="batch_cancel")])
    await update.message.reply_text(
        t(update, "batch_menu", count=len(valid), extra=extra),
        reply_markup=InlineKeyboardMarkup(rows))


async def batch_package(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = ctx.user_data.get("batch")
    if not d:
        await q.message.reply_text(t(update, "batch_help"))
        return
    d["product"] = q.data.removeprefix("batch_pkg_")
    item = d["products"][d["product"]]
    count = len(d["addresses"])
    total_trx = (Decimal(item["price_trx"]) * count).quantize(
        Decimal("0.000001"))
    d["total_trx"] = str(total_trx)
    rows = []
    usdt_part = ""
    if item.get("price_usdt"):
        total_usdt = (Decimal(item["price_usdt"]) * count).quantize(
            Decimal("0.000001"))
        d["total_usdt"] = str(total_usdt)
        usdt_part = t(update, "energy_usdt_part",
                      price_usdt=_trim_price(str(total_usdt)))
        rows.append([InlineKeyboardButton(
            t(update, "batch_pay_balance",
              total_usdt=_trim_price(str(total_usdt))),
            callback_data="batch_pay_balance")])
    rows.append([InlineKeyboardButton(
        t(update, "batch_pay_trx", total_trx=_trim_price(str(total_trx))),
        callback_data="batch_pay_trx")])
    rows.append([InlineKeyboardButton(t(update, "cancel"),
                                      callback_data="batch_cancel")])
    await q.message.reply_text(
        t(update, "batch_pay_menu",
          product=t(update, f"energy_name_{d['product']}"), count=count,
          total_trx=_trim_price(str(total_trx)), usdt_part=usdt_part),
        reply_markup=InlineKeyboardMarkup(rows))


async def _watch_batch(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                       batch_id: str, msg_id: int):
    chat_id = update.effective_chat.id
    lang = _lang(update)
    deadline = asyncio.get_event_loop().time() + 35 * 60
    announced = False
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(15)
        try:
            status, data = await _api(update, "GET",
                                      f"/api/energy/batch/{batch_id}")
        except Exception:
            continue
        if status != 200:
            continue
        st = data.get("status")
        if st == "processing" and not announced:
            announced = True
            try:
                await ctx.bot.edit_message_text(
                    I18N[lang]["batch_received"], chat_id=chat_id,
                    message_id=msg_id)
            except Exception:
                pass
        elif st == "done":
            results = data.get("results", [])
            failed_paid = any(r["status"] == "failed_paid" for r in results)
            part = (SafeHtml(I18N[lang]["batch_failed_paid_part"])
                    if failed_paid else "")
            await ctx.bot.send_message(
                chat_id, _batch_result_text(update, results, part))
            return
        elif st == "expired":
            await ctx.bot.send_message(chat_id, I18N[lang]["batch_expired"])
            return
    await ctx.bot.send_message(chat_id, I18N[lang]["batch_timeout"])


async def batch_pay(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = ctx.user_data.get("batch")
    if not d or "product" not in d:
        await q.message.reply_text(t(update, "batch_help"))
        return
    pay_method = q.data.removeprefix("batch_pay_")
    try:
        status, data = await _api(update, "POST", "/api/energy/batch",
                                  {"product": d["product"],
                                   "addresses": d["addresses"],
                                   "pay_method": pay_method})
    except Exception as e:
        await q.message.reply_text(t(update, "order_failed", error=str(e)))
        return
    if status == 503:
        await q.message.reply_text(t(update, "energy_coming_soon"))
        return
    if status == 402:
        await q.message.reply_text(t(
            update, "batch_insufficient",
            need=_trim_price(data.get("need_usdt", "?")),
            balance=data.get("balance", "?")))
        return
    if status != 200:
        await q.message.reply_text(
            t(update, "order_failed", error=_err_text(data)))
        return
    ctx.user_data.pop("batch", None)
    if pay_method == "balance":
        refunded = Decimal(data.get("refunded_usdt") or "0")
        part = (t(update, "batch_refunded_part",
                  refunded=_trim_price(str(refunded))) if refunded > 0 else "")
        await q.message.reply_text(
            _batch_result_text(update, data.get("results", []), part))
        return
    msg = await q.message.reply_text(t(
        update, "batch_instructions", count=data["count"],
        pay_address=data["pay_address"], pay_amount=data["pay_amount"]))
    ctx.application.create_task(_watch_batch(
        update, ctx, data["batch_id"], msg.message_id))


async def batch_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("batch", None)
    await update.callback_query.answer()
    await update.callback_query.message.reply_text(t(update, "cancelled"))


async def _shorthand(update: Update, ctx: ContextTypes.DEFAULT_TYPE, code: str):
    """地址簿简写 a2：后端解析标签+笔数，余额付。标签不存在且无地址簿则静默。"""
    try:
        status, data = await _api(update, "POST", "/api/energy/shorthand",
                                  {"code": code})
    except Exception:
        return  # 普通文本不打扰
    if status == 404:
        if data.get("has_book"):
            await update.message.reply_text(t(update, "shorthand_not_found"))
        return
    if status == 400 and "count_out_of_range" in _err_text(data):
        await update.message.reply_text(t(update, "shorthand_count_cap"))
        return
    if status == 402:
        await update.message.reply_text(t(
            update, "shorthand_insufficient", label=data.get("label", ""),
            count=data.get("count", ""), need=_trim_price(data.get("need_usdt", "?")),
            balance=data.get("balance", "?")))
        return
    if status == 503:
        await update.message.reply_text(t(update, "energy_coming_soon"))
        return
    if status != 200:
        await update.message.reply_text(
            t(update, "order_failed", error=_err_text(data)))
        return
    results = data.get("results", [])
    ok = sum(1 for r in results if r["status"] in ("success", "processing"))
    refunded = Decimal(data.get("refunded_usdt") or "0")
    part = (t(update, "batch_refunded_part",
              refunded=_trim_price(str(refunded))) if refunded > 0 else "")
    await update.message.reply_text(t(
        update, "shorthand_result", label=data["label"], count=data["count"],
        ok=ok, address=data["address"],
        total_usdt=_trim_price(data["total_usdt"]),
        balance=data["balance_after"], refunded_part=part))


# ---- 笔数套餐流程 ----
async def _package_info(update: Update):
    status, data = await _api(update, "GET", "/api/energy/package/info")
    return status, data


async def package_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    message = (update.callback_query.message if update.callback_query
               else update.message)
    if update.callback_query:
        await update.callback_query.answer()
    try:
        status, info = await _package_info(update)
        if status == 503:
            await message.reply_text(t(update, "energy_coming_soon"))
            return ConversationHandler.END
        if status != 200:
            await message.reply_text(
                t(update, "quote_failed", error=_err_text(info)))
            return ConversationHandler.END
        s2, data = await _api(update, "GET", "/api/energy/packages")
        items = data.get("items", []) if s2 == 200 else []
    except Exception as e:
        await message.reply_text(t(update, "query_failed", error=str(e)))
        return ConversationHandler.END
    ctx.user_data["package"] = {"info": info, "items": items}
    rows = [[InlineKeyboardButton(
        f"🔁 {_short_addr(i['address'])}｜{i['remaining']}/{i['total']}｜"
        f"{t(update, 'package_status_' + i['status']).split(' ')[0]}",
        callback_data=f"pkg_open_{i['id']}")] for i in items]
    rows.append([InlineKeyboardButton(t(update, "package_btn_new"),
                                      callback_data="pkg_new")])
    rows.append([InlineKeyboardButton(t(update, "cancel"),
                                      callback_data="pkg_cancel")])
    list_part = (t(update, "package_list_header") if items
                 else t(update, "package_none"))
    await message.reply_text(
        t(update, "package_intro",
          price=_trim_price(info["price_trx_per_transfer"]),
          list_part=list_part),
        reply_markup=InlineKeyboardMarkup(rows))
    return P_MENU


async def package_open(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    pkg_id = int(q.data.removeprefix("pkg_open_"))
    items = ctx.user_data.get("package", {}).get("items", [])
    pkg = next((i for i in items if i["id"] == pkg_id), None)
    if not pkg:
        try:
            s2, data = await _api(update, "GET", "/api/energy/packages")
            pkg = next((i for i in data.get("items", [])
                        if i["id"] == pkg_id), None)
        except Exception:
            pkg = None
    if not pkg:
        await q.message.reply_text(t(update, "package_not_found"))
        return P_MENU
    ctx.user_data.setdefault("package", {})["current"] = pkg
    rows = [[InlineKeyboardButton(t(update, "package_btn_more"),
                                  callback_data=f"pkg_more_{pkg_id}")]]
    if pkg["status"] == "active":
        rows.append([InlineKeyboardButton(t(update, "package_btn_pause"),
                                          callback_data=f"pkg_pause_{pkg_id}")])
    elif pkg["status"] == "paused":
        rows.append([InlineKeyboardButton(t(update, "package_btn_resume"),
                                          callback_data=f"pkg_resume_{pkg_id}")])
    if pkg["status"] != "unbound":
        rows.append([InlineKeyboardButton(t(update, "package_btn_unbind"),
                                          callback_data=f"pkg_unbind_{pkg_id}")])
    rows.append([InlineKeyboardButton(t(update, "package_btn_list"),
                                      callback_data="pkg_list")])
    await q.message.reply_text(
        t(update, "package_detail", address=pkg["address"],
          remaining=pkg["remaining"], total=pkg["total"],
          status=t(update, "package_status_" + pkg["status"])),
        reply_markup=InlineKeyboardMarkup(rows))
    return P_MENU


async def package_action(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    action, _, pkg_id = q.data.removeprefix("pkg_").partition("_")
    try:
        status, data = await _api(
            update, "POST", f"/api/energy/packages/{pkg_id}/{action}", {})
    except Exception as e:
        await q.message.reply_text(t(update, "query_failed", error=str(e)))
        return P_MENU
    if status != 200:
        await q.message.reply_text(t(update, "package_not_found"))
        return P_MENU
    key = {"pause": "package_paused", "resume": "package_resumed",
           "unbind": "package_unbound"}[action]
    await q.message.reply_text(t(update, key))
    return await package_start(update, ctx)


async def package_new(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    rows = []
    try:
        items, _ = await _book_items(update)
    except Exception:
        items = None
    for i in (items or []):
        rows.append([InlineKeyboardButton(
            f"📒 {i['label']} · {_short_addr(i['address'])}",
            callback_data=f"pkg_book_{i['id']}")])
    rows.append([InlineKeyboardButton(t(update, "cancel"),
                                      callback_data="pkg_cancel")])
    await q.message.reply_text(t(update, "package_choose_address"),
                               reply_markup=InlineKeyboardMarkup(rows))
    return P_ADDR


async def _package_size_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                             message, address: str):
    d = ctx.user_data.setdefault("package", {})
    d["address"] = address
    info = d.get("info")
    if not info:
        status, info = await _package_info(update)
        if status != 200:
            await message.reply_text(t(update, "energy_coming_soon"))
            return ConversationHandler.END
        d["info"] = info
    price = Decimal(info["price_trx_per_transfer"])
    rows = [[InlineKeyboardButton(
        t(update, "package_size_btn", size=size,
          total=_trim_price(str((price * size).quantize(
              Decimal("0.000001"))))),
        callback_data=f"pkg_size_{size}")] for size in info.get("sizes", [])]
    rows.append([InlineKeyboardButton(t(update, "cancel"),
                                      callback_data="pkg_cancel")])
    await message.reply_text(
        t(update, "package_size_menu", address=address,
          price=_trim_price(info["price_trx_per_transfer"])),
        reply_markup=InlineKeyboardMarkup(rows))
    return P_SIZE


async def package_book_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    address = await _preset_from_callback(update, q.data, ("pkg_book_",))
    # _preset_from_callback 只认 act_/book_ 前缀，pkg_book_ 手动查
    if not address:
        entry_id = q.data.removeprefix("pkg_book_")
        try:
            items, _ = await _book_items(update)
        except Exception:
            items = None
        entry = next((i for i in (items or [])
                      if str(i["id"]) == entry_id), None)
        address = entry["address"] if entry else None
    if not address:
        await q.message.reply_text(t(update, "book_not_found"))
        return P_ADDR
    return await _package_size_menu(update, ctx, q.message, address)


async def package_address_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    address = (update.message.text or "").strip()
    if not valid_tron_address(address):
        await update.message.reply_text(t(update, "invalid_address"),
                                        reply_markup=_cancel_kb(update, "pkg"))
        return P_ADDR
    return await _package_size_menu(update, ctx, update.message, address)


async def package_more(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    pkg = ctx.user_data.get("package", {}).get("current")
    if not pkg:
        await q.message.reply_text(t(update, "package_not_found"))
        return P_MENU
    return await _package_size_menu(update, ctx, q.message, pkg["address"])


async def package_size(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = ctx.user_data["package"]
    d["size"] = int(q.data.removeprefix("pkg_size_"))
    info = d["info"]
    price = Decimal(info["price_trx_per_transfer"])
    total_trx = (price * d["size"]).quantize(Decimal("0.000001"))
    rows, usdt_part = [], ""
    if info.get("price_usdt_per_transfer"):
        total_usdt = (Decimal(info["price_usdt_per_transfer"])
                      * d["size"]).quantize(Decimal("0.000001"))
        usdt_part = t(update, "energy_usdt_part",
                      price_usdt=_trim_price(str(total_usdt)))
        rows.append([InlineKeyboardButton(
            t(update, "package_pay_balance",
              total_usdt=_trim_price(str(total_usdt))),
            callback_data="pkg_pay_balance")])
    rows.append([InlineKeyboardButton(
        t(update, "package_pay_trx", total_trx=_trim_price(str(total_trx))),
        callback_data="pkg_pay_trx")])
    rows.append([InlineKeyboardButton(t(update, "cancel"),
                                      callback_data="pkg_cancel")])
    await q.message.reply_text(
        t(update, "package_pay_menu", address=d["address"], size=d["size"],
          total_trx=_trim_price(str(total_trx)), usdt_part=usdt_part),
        reply_markup=InlineKeyboardMarkup(rows))
    return P_PAY


async def _watch_package_order(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                               order_id: int, msg_id: int, address: str):
    chat_id = update.effective_chat.id
    lang = _lang(update)
    deadline = asyncio.get_event_loop().time() + 35 * 60
    announced = False
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(15)
        try:
            status, data = await _api(update, "GET",
                                      f"/api/energy/order/{order_id}")
        except Exception:
            continue
        if status != 200:
            continue
        st = data.get("status")
        if st in ("paid", "processing") and not announced:
            announced = True
            try:
                await ctx.bot.edit_message_text(
                    I18N[lang]["energy_received"], chat_id=chat_id,
                    message_id=msg_id)
            except Exception:
                pass
        elif st == "success":
            await ctx.bot.send_message(
                chat_id, _fmt(lang, "package_done_watch", address=address))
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


async def package_pay(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = ctx.user_data.get("package", {})
    if not d.get("address") or not d.get("size"):
        await q.message.reply_text(t(update, "package_not_found"))
        return ConversationHandler.END
    pay_method = q.data.removeprefix("pkg_pay_")
    try:
        status, data = await _api(update, "POST", "/api/energy/package/order",
                                  {"address": d["address"], "size": d["size"],
                                   "pay_method": pay_method})
    except Exception as e:
        await q.message.reply_text(t(update, "order_failed", error=str(e)))
        return ConversationHandler.END
    if status == 503:
        await q.message.reply_text(t(update, "energy_coming_soon"))
        return ConversationHandler.END
    if status == 402:
        await q.message.reply_text(t(
            update, "package_insufficient",
            need=_trim_price(data.get("need_usdt", "?")),
            balance=data.get("balance", "?")))
        return P_PAY
    if status != 200:
        await q.message.reply_text(
            t(update, "order_failed", error=_err_text(data)))
        return ConversationHandler.END
    if pay_method == "balance":
        pkg = data["package"]
        await q.message.reply_text(t(
            update, "package_success", address=pkg["address"],
            remaining=pkg["remaining"], total=pkg["total"]))
        return ConversationHandler.END
    msg = await q.message.reply_text(t(
        update, "package_instructions", size=data["size"],
        pay_address=data["pay_address"], pay_amount=data["pay_amount"]))
    ctx.application.create_task(_watch_package_order(
        update, ctx, data["order_id"], msg.message_id, d["address"]))
    return ConversationHandler.END


async def package_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("package", None)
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
               ("orders", "My orders"), ("flash", "Flash rent energy"),
               ("price", "Price list"), ("book", "Address book"),
               ("batch", "Batch order"), ("package", "Transfer package"),
               ("exchange", "Flash exchange USDT to TRX"), ("help", "Help")],
        "en": [("start", "Open store"), ("trx", "Buy TRX"),
               ("energy", "Rent TRON energy"), ("balance", "My balance"),
               ("orders", "My orders"), ("flash", "Flash rent energy"),
               ("price", "Price list"), ("book", "Address book"),
               ("batch", "Batch order"), ("package", "Transfer package"),
               ("exchange", "Flash exchange USDT to TRX"), ("help", "Help")],
        "zh": [("start", "打开商店"), ("trx", "购买 TRX"),
               ("energy", "租波场能量"), ("balance", "查我的余额"),
               ("orders", "查我的订单"), ("flash", "能量闪租"),
               ("price", "价格表"), ("book", "地址簿"), ("batch", "批量下单"),
               ("package", "笔数套餐"), ("exchange", "闪兑 USDT 换 TRX"),
               ("help", "帮助")],
        "vi": [("start", "Mở cửa hàng"), ("trx", "Mua TRX"),
               ("energy", "Thuê năng lượng TRON"), ("balance", "Số dư của tôi"),
               ("orders", "Đơn hàng của tôi"), ("flash", "Thuê nhanh"),
               ("price", "Bảng giá"), ("book", "Sổ địa chỉ"),
               ("batch", "Đặt hàng loạt"), ("package", "Gói lượt chuyển"),
               ("exchange", "Đổi nhanh USDT sang TRX"),
               ("help", "Trợ giúp")],
    },
    "trx": {
        None: [("start", "Start / main menu"), ("trx", "Buy TRX"),
               ("energy", "Rent TRON energy"), ("balance", "My balance"),
               ("orders", "My orders"), ("flash", "Flash rent energy"),
               ("price", "Price list"), ("book", "Address book"),
               ("batch", "Batch order"), ("package", "Transfer package"),
               ("exchange", "Flash exchange USDT to TRX"), ("help", "Help")],
        "en": [("start", "Start / main menu"), ("trx", "Buy TRX"),
               ("energy", "Rent TRON energy"), ("balance", "My balance"),
               ("orders", "My orders"), ("flash", "Flash rent energy"),
               ("price", "Price list"), ("book", "Address book"),
               ("batch", "Batch order"), ("package", "Transfer package"),
               ("exchange", "Flash exchange USDT to TRX"), ("help", "Help")],
        "zh": [("start", "开始 / 主菜单"), ("trx", "购买 TRX"),
               ("energy", "租波场能量"), ("balance", "查我的余额"),
               ("orders", "查我的订单"), ("flash", "能量闪租"),
               ("price", "价格表"), ("book", "地址簿"), ("batch", "批量下单"),
               ("package", "笔数套餐"), ("exchange", "闪兑 USDT 换 TRX"),
               ("help", "帮助")],
        "vi": [("start", "Bắt đầu / Menu chính"), ("trx", "Mua TRX"),
               ("energy", "Thuê năng lượng TRON"), ("balance", "Số dư của tôi"),
               ("orders", "Đơn hàng của tôi"), ("flash", "Thuê nhanh"),
               ("price", "Bảng giá"), ("book", "Sổ địa chỉ"),
               ("batch", "Đặt hàng loạt"), ("package", "Gói lượt chuyển"),
               ("exchange", "Đổi nhanh USDT sang TRX"),
               ("help", "Trợ giúp")],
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
                      CallbackQueryHandler(trx_start, pattern="^trx_start$"),
                      CallbackQueryHandler(
                          trx_start_preset,
                          pattern=r"^(act_trx_T[1-9A-HJ-NP-Za-km-z]{33}|book_buy_\d+)$")],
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
                      CallbackQueryHandler(energy_start, pattern="^energy_start$"),
                      CallbackQueryHandler(
                          energy_start_preset,
                          pattern=r"^(act_energy_T[1-9A-HJ-NP-Za-km-z]{33}|book_rent_\d+)$")],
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
    # 地址簿添加对话（发地址下单 handler 在最后，对话内输入优先）
    app.add_handler(ConversationHandler(
        entry_points=[CallbackQueryHandler(book_add_start, pattern="^book_add$")],
        states={BOOK_ADD: [MessageHandler(filters.TEXT & ~filters.COMMAND,
                                         book_add_input)]},
        fallbacks=[CommandHandler("cancel", book_cancel),
                   CallbackQueryHandler(book_cancel, pattern="^book_cancel$")],
        allow_reentry=True,
    ))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("orders", orders))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(ConversationHandler(
        entry_points=[CommandHandler("package", package_start),
                      CallbackQueryHandler(package_start,
                                           pattern="^menu_package$")],
        states={
            P_MENU: [CallbackQueryHandler(package_open,
                                          pattern=r"^pkg_open_\d+$"),
                     CallbackQueryHandler(package_new, pattern="^pkg_new$"),
                     CallbackQueryHandler(package_start, pattern="^pkg_list$"),
                     CallbackQueryHandler(
                         package_action,
                         pattern=r"^pkg_(pause|resume|unbind)_\d+$"),
                     CallbackQueryHandler(package_more,
                                          pattern=r"^pkg_more_\d+$")],
            P_ADDR: [CallbackQueryHandler(package_book_pick,
                                          pattern=r"^pkg_book_\d+$"),
                     MessageHandler(filters.TEXT & ~filters.COMMAND,
                                    package_address_input)],
            P_SIZE: [CallbackQueryHandler(package_size,
                                          pattern=r"^pkg_size_\d+$")],
            P_PAY: [CallbackQueryHandler(package_pay,
                                         pattern="^pkg_pay_(balance|trx)$")],
        },
        fallbacks=[CommandHandler("cancel", package_cancel),
                   CallbackQueryHandler(package_cancel,
                                        pattern="^pkg_cancel$")],
        allow_reentry=True,
    ))
    app.add_handler(CommandHandler("batch", batch_help))
    app.add_handler(CallbackQueryHandler(batch_package,
                                         pattern="^batch_pkg_"))
    app.add_handler(CallbackQueryHandler(batch_pay,
                                         pattern="^batch_pay_(balance|trx)$"))
    app.add_handler(CallbackQueryHandler(batch_cancel,
                                         pattern="^batch_cancel$"))
    app.add_handler(CommandHandler("flash", flash_page))
    app.add_handler(CommandHandler("exchange", exchange_page))
    app.add_handler(CommandHandler("price", price_page))
    app.add_handler(CommandHandler("book", book_list))
    # 菜单/地址簿/发地址动作回调（两模式都注册；商店键盘不变，靠命令进入）
    app.add_handler(CallbackQueryHandler(flash_page, pattern="^menu_flash$"))
    app.add_handler(CallbackQueryHandler(exchange_page,
                                         pattern="^menu_exchange$"))
    app.add_handler(CallbackQueryHandler(price_page, pattern="^menu_price$"))
    app.add_handler(CallbackQueryHandler(book_list, pattern="^menu_book$"))
    app.add_handler(CallbackQueryHandler(book_open, pattern=r"^book_open_\d+$"))
    app.add_handler(CallbackQueryHandler(book_delete, pattern=r"^book_del_\d+$"))
    app.add_handler(CallbackQueryHandler(
        act_save, pattern=r"^act_save_T[1-9A-HJ-NP-Za-km-z]{33}$"))
    if mode == "trx":
        # /start 菜单按钮（余额/订单/帮助）走回调，复用同一批 handler
        app.add_handler(CallbackQueryHandler(balance, pattern="^menu_balance$"))
        app.add_handler(CallbackQueryHandler(orders, pattern="^menu_orders$"))
        app.add_handler(CallbackQueryHandler(help_cmd, pattern="^menu_help$"))
    # 直接发波场地址下单：同组最后注册，对话/命令先匹配（PTB 同组首个匹配胜出）
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,
                                   address_message))
    return app


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("请先在 .env 里填 TELEGRAM_BOT_TOKEN（@BotFather 获取）")
    app = build_application(TELEGRAM_BOT_TOKEN, "store")
    print(f"Bot running as @{BOT_USERNAME or '?'} — Mini App: {MINI_APP_URL}")
    app.run_polling()


if __name__ == "__main__":
    main()
