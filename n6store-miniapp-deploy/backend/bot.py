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
import os
from decimal import Decimal, InvalidOperation

import httpx
from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup,
                      Update, WebAppInfo)
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, ConversationHandler, MessageHandler, filters)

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
        "welcome": "欢迎来到 N6Store 商店！\n\n先在 Mini App 里用 USDT-TRC20 充值内部余额，再购买 Telegram Premium / Stars、eSIM、链上手续费和长期接码号码。\n也可以直接点「购买 TRX」买 TRX 币、「租能量」租波场能量，余额或直付都可以。\n命令：/trx 买 TRX，/energy 租能量，/balance 查余额，/orders 查订单，/help 帮助。",
        "open_shop": "🛍️ 打开商店 Mini App",
        "buy_trx": "⚡ 购买 TRX",
        "choose_package": "选择要购买的 TRX 数量：",
        "custom": "自定义数量",
        "custom_prompt": "请输入 TRX 数量（1-1600）：",
        "invalid_amount": "数量无效，请输入 1-1600 之间的数字：",
        "enter_address": "请输入接收 TRX 的波场地址（T 开头 34 位）：",
        "invalid_address": "地址无效（校验和不对），请重新输入波场地址：",
        "quote": "报价确认\n\n购买：{amount} TRX\n价格：{price} USDT\n接收地址：{address}\n\n请选择付款方式：",
        "pay_balance": "💰 内部余额付款",
        "pay_usdt": "💵 USDT-TRC20 直付",
        "cancel": "取消",
        "cancelled": "已取消。",
        "confirm": "请确认订单\n\n购买：{amount} TRX\n价格：{price} USDT\n接收地址：{address}\n付款方式：{method}",
        "confirm_btn": "✅ 确认下单",
        "back_btn": "⬅️ 返回",
        "method_balance": "内部余额",
        "method_usdt": "USDT-TRC20 直付",
        "quote_failed": "报价失败：{error}\n请稍后再试 /trx。",
        "order_failed": "下单失败：{error}",
        "balance_success": "✅ 购买成功！{amount} TRX 正在发送到 {address}\n实付：{price} USDT，内部余额剩余：{balance} USDT",
        "balance_processing": "⏳ 订单处理中，{amount} TRX 将发送到 {address}\n实付：{price} USDT，内部余额剩余：{balance} USDT\n稍后用 /orders 查看状态。",
        "balance_failed": "❌ 下单失败，款项已退回内部余额（剩余 {balance} USDT）。请稍后再试。",
        "insufficient": "内部余额不足（需 {price} USDT）。\n请先在 Mini App「充值」页用 USDT-TRC20 充值，或改用 USDT 直付重新下单 /trx。",
        "usdt_instructions": "请在 30 分钟内向下面地址转账 USDT-TRC20：\n\n收款地址：\n{pay_address}\n\n转账金额（必须一分不差，含全部小数）：\n{pay_amount} USDT\n\n⚠️ 金额必须与上面完全一致，系统靠金额认单；金额不对无法自动发货。\n到账后 {amount} TRX 将自动发送到 {address}，我会在这里通知你。",
        "usdt_received": "✅ 已收到付款，正在发送 TRX，请稍候…",
        "usdt_success": "✅ 购买成功！{amount} TRX 已发送到 {address}",
        "usdt_failed_paid": "⚠️ 已收到你的付款，但发货失败。款项不会丢失，请联系客服处理退款（订单号 {order_id}）。",
        "usdt_expired": "⌛ 订单已过期（30 分钟未收到付款）。如需购买请重新 /trx，不要再向旧订单金额转账。",
        "usdt_timeout": "订单仍在处理中，请稍后用 /orders 查看，或联系客服（订单号 {order_id}）。",
        "rent_energy": "🔋 租能量",
        "energy_intro": "波场能量租赁：转 USDT-TRC20 别直接烧 TRX（约 6.5 TRX/次），租能量更省。\n\n请选择套餐：\n\n一点 TRX 都没有？先 /trx 买一点 TRX，再回来租能量。",
        "energy_name_transfer": "1 次转账（131k 能量）",
        "energy_name_65k": "65,000 能量 / 1 小时",
        "energy_name_131k": "131,000 能量 / 1 小时",
        "energy_coming_soon": "🔋 能量租赁即将上线，敬请期待！\n先用 /trx 买 TRX 也可以转 USDT。",
        "energy_enter_address": "请输入接收能量的波场地址（T 开头 34 位，须已激活）：",
        "energy_quote": "订单确认\n\n套餐：{product}\n价格：{price_trx} TRX{price_usdt_part}\n接收地址：{address}\n\n请选择付款方式：",
        "energy_usdt_part": " ≈ {price_usdt} USDT",
        "energy_pay_balance": "💰 内部余额（{price_usdt} USDT）",
        "energy_pay_trx": "⚡ TRX 直付（{price_trx} TRX）",
        "energy_confirm": "请确认订单\n\n套餐：{product}\n价格：{price}\n接收地址：{address}\n付款方式：{method}",
        "energy_method_balance": "内部余额",
        "energy_method_trx": "TRX 直付",
        "energy_balance_success": "✅ 能量已委托到 {address}，可以转 USDT 了。\n实付：{price_usdt} USDT，内部余额剩余：{balance} USDT",
        "energy_balance_processing": "⏳ 能量委托中，稍后到账 {address}。\n实付：{price_usdt} USDT，内部余额剩余：{balance} USDT\n稍后用 /orders 查看状态。",
        "energy_balance_failed": "❌ 发货失败，款项已退回内部余额（剩余 {balance} USDT）。请稍后再试。",
        "energy_insufficient": "内部余额不足（需 {price_usdt} USDT）。\n请先在 Mini App「充值」页用 USDT-TRC20 充值，或改用 TRX 直付重新下单 /energy。",
        "energy_rate_unavailable": "暂时无法用内部余额付款（汇率不可用），请改用 TRX 直付重新下单 /energy。",
        "energy_trx_instructions": "请在 30 分钟内向下面地址转账 TRX：\n\n收款地址：\n{pay_address}\n\n转账金额（必须一分不差，含全部小数）：\n{pay_amount} TRX\n\n⚠️ 金额必须与上面完全一致，系统靠金额认单；金额不对无法自动发货。\n到账后能量将自动委托到 {address}，我会在这里通知你。",
        "energy_received": "✅ 已收到付款，正在委托能量，请稍候…",
        "energy_success": "✅ 能量已委托到 {address}，可以转 USDT 了。",
        "energy_failed_paid": "⚠️ 已收到你的付款，但发货失败。款项不会丢失，请联系客服处理退款（订单号 {order_id}）。",
        "energy_expired": "⌛ 订单已过期（30 分钟未收到付款）。如需租能量请重新 /energy，不要再向旧订单金额转账。",
        "energy_timeout": "订单仍在处理中，请稍后用 /orders 查看，或联系客服（订单号 {order_id}）。",
        "help": "/start 打开商店\n/trx 购买 TRX 币\n/energy 租波场能量\n/balance 查内部余额\n/orders 查最近订单\n/help 帮助\n\n充值：USDT-TRC20，转到 Mini App 显示的地址，提交金额+交易哈希，等管理员确认。",
        # 独立 TRX/能量专用机器人（mode="trx"）文案
        "welcome_trx": "欢迎来到 TRX / 能量机器人！\n\n⚡ 买 TRX 币：选套餐或自定义数量，USDT-TRC20 直付或内部余额付款，自动发币。\n🔋 租波场能量：转 USDT 别直接烧 TRX（约 6.5 TRX/次），租能量更省，TRX 直付或内部余额付款。\n\n一点 TRX 都没有？先点「购买 TRX」买一点。钱包里已有一些 TRX？租能量更划算。\n命令：/trx 买 TRX，/energy 租能量，/balance 查余额，/orders 查订单，/help 帮助。",
        "help_trx": "/start 主菜单\n/trx 购买 TRX 币（USDT-TRC20 直付或内部余额）\n/energy 租波场能量（TRX 直付或内部余额）\n/balance 查内部余额\n/orders 查最近订单\n/help 帮助\n\n直付订单请按含全部小数的精确金额转账，30 分钟内有效，系统靠金额认单、自动发货。内部余额为可选付款方式，如需充值请联系客服。",
        "btn_balance": "💰 我的余额",
        "btn_orders": "🧾 我的订单",
        "btn_help": "❓ 帮助",
        "insufficient_trx": "内部余额不足（需 {price} USDT）。\n请改用 USDT-TRC20 直付重新下单 /trx，或联系客服充值余额。",
        "energy_insufficient_trx": "内部余额不足（需 {price_usdt} USDT）。\n请改用 TRX 直付重新下单 /energy，或联系客服充值余额。",
        "balance_info_trx": "💰 内部余额：{balance} USDT\n\n内部余额是可选付款方式，买 TRX 可用 USDT-TRC20 直付，租能量可用 TRX 直付，都不用先充值。如需充值余额请联系客服。",
        "orders_empty_trx": "暂无订单。点 /trx 买 TRX，或 /energy 租能量。",
        "orders_header_trx": "最近订单：",
        "query_failed": "查询失败：{error}",
    },
    "en": {
        "welcome": "Welcome to the N6Store shop!\n\nTop up your internal balance with USDT-TRC20 in the Mini App, then buy Telegram Premium / Stars, eSIM, chain gas and long-term SMS numbers.\nOr tap \"Buy TRX\" / \"Rent Energy\" to buy TRX or rent TRON energy with balance or direct payment.\nCommands: /trx buy TRX, /energy rent energy, /balance, /orders, /help.",
        "open_shop": "🛍️ Open Shop Mini App",
        "buy_trx": "⚡ Buy TRX",
        "choose_package": "Choose how much TRX to buy:",
        "custom": "Custom amount",
        "custom_prompt": "Enter TRX amount (1-1600):",
        "invalid_amount": "Invalid amount. Enter a number between 1 and 1600:",
        "enter_address": "Enter the Tron address to receive TRX (starts with T, 34 chars):",
        "invalid_address": "Invalid address (checksum mismatch). Please re-enter your Tron address:",
        "quote": "Quote\n\nBuy: {amount} TRX\nPrice: {price} USDT\nReceive address: {address}\n\nChoose payment method:",
        "pay_balance": "💰 Pay with balance",
        "pay_usdt": "💵 Pay USDT-TRC20",
        "cancel": "Cancel",
        "cancelled": "Cancelled.",
        "confirm": "Confirm order\n\nBuy: {amount} TRX\nPrice: {price} USDT\nReceive address: {address}\nPayment: {method}",
        "confirm_btn": "✅ Confirm",
        "back_btn": "⬅️ Back",
        "method_balance": "Internal balance",
        "method_usdt": "USDT-TRC20 direct",
        "quote_failed": "Quote failed: {error}\nPlease try /trx again later.",
        "order_failed": "Order failed: {error}",
        "balance_success": "✅ Success! {amount} TRX is being sent to {address}\nPaid: {price} USDT, balance left: {balance} USDT",
        "balance_processing": "⏳ Order processing, {amount} TRX will be sent to {address}\nPaid: {price} USDT, balance left: {balance} USDT\nCheck /orders later.",
        "balance_failed": "❌ Order failed, payment refunded to your balance (left: {balance} USDT). Please try again later.",
        "insufficient": "Insufficient balance (need {price} USDT).\nTop up with USDT-TRC20 in the Mini App first, or restart /trx and pay USDT directly.",
        "usdt_instructions": "Send USDT-TRC20 to the address below within 30 minutes:\n\nPay to:\n{pay_address}\n\nExact amount (must match to the last decimal):\n{pay_amount} USDT\n\n⚠️ The amount must be EXACTLY as shown — we match your payment by amount. Wrong amount cannot be delivered automatically.\nOnce received, {amount} TRX will be sent to {address} automatically. I'll notify you here.",
        "usdt_received": "✅ Payment received, sending your TRX…",
        "usdt_success": "✅ Success! {amount} TRX sent to {address}",
        "usdt_failed_paid": "⚠️ We received your payment but delivery failed. Your funds are safe — please contact support for a refund (order {order_id}).",
        "usdt_expired": "⌛ Order expired (no payment within 30 minutes). Start again with /trx and do not pay the old amount.",
        "usdt_timeout": "Order still processing. Check /orders later or contact support (order {order_id}).",
        "rent_energy": "🔋 Rent Energy",
        "energy_intro": "TRON energy rental: don't burn ~6.5 TRX per USDT-TRC20 transfer — rent energy and save.\n\nChoose a package:\n\nNo TRX at all? Buy some first with /trx, then come back.",
        "energy_name_transfer": "1 transfer (131k energy)",
        "energy_name_65k": "65,000 energy / 1 hour",
        "energy_name_131k": "131,000 energy / 1 hour",
        "energy_coming_soon": "🔋 Energy rental is coming soon!\nMeanwhile you can buy TRX with /trx.",
        "energy_enter_address": "Enter the Tron address to receive energy (starts with T, 34 chars, must be activated):",
        "energy_quote": "Order\n\nPackage: {product}\nPrice: {price_trx} TRX{price_usdt_part}\nReceive address: {address}\n\nChoose payment method:",
        "energy_usdt_part": " ≈ {price_usdt} USDT",
        "energy_pay_balance": "💰 Balance ({price_usdt} USDT)",
        "energy_pay_trx": "⚡ Pay TRX ({price_trx} TRX)",
        "energy_confirm": "Confirm order\n\nPackage: {product}\nPrice: {price}\nReceive address: {address}\nPayment: {method}",
        "energy_method_balance": "Internal balance",
        "energy_method_trx": "TRX direct",
        "energy_balance_success": "✅ Energy delegated to {address} — you can send USDT now.\nPaid: {price_usdt} USDT, balance left: {balance} USDT",
        "energy_balance_processing": "⏳ Energy delegation in progress, arriving at {address} shortly.\nPaid: {price_usdt} USDT, balance left: {balance} USDT\nCheck /orders later.",
        "energy_balance_failed": "❌ Delivery failed, payment refunded to your balance (left: {balance} USDT). Please try again later.",
        "energy_insufficient": "Insufficient balance (need {price_usdt} USDT).\nTop up with USDT-TRC20 in the Mini App first, or restart /energy and pay TRX directly.",
        "energy_rate_unavailable": "Balance payment is temporarily unavailable (rate unknown). Please restart /energy and pay TRX directly.",
        "energy_trx_instructions": "Send TRX to the address below within 30 minutes:\n\nPay to:\n{pay_address}\n\nExact amount (must match to the last decimal):\n{pay_amount} TRX\n\n⚠️ The amount must be EXACTLY as shown — we match your payment by amount. Wrong amount cannot be delivered automatically.\nOnce received, energy will be delegated to {address} automatically. I'll notify you here.",
        "energy_received": "✅ Payment received, delegating energy…",
        "energy_success": "✅ Energy delegated to {address} — you can send USDT now.",
        "energy_failed_paid": "⚠️ We received your payment but delivery failed. Your funds are safe — please contact support for a refund (order {order_id}).",
        "energy_expired": "⌛ Order expired (no payment within 30 minutes). Start again with /energy and do not pay the old amount.",
        "energy_timeout": "Order still processing. Check /orders later or contact support (order {order_id}).",
        "help": "/start open shop\n/trx buy TRX\n/energy rent TRON energy\n/balance check balance\n/orders recent orders\n/help help\n\nTop up: USDT-TRC20 to the address shown in the Mini App, submit amount + tx hash, wait for admin confirmation.",
        # Dedicated TRX/energy bot (mode="trx") strings
        "welcome_trx": "Welcome to the TRX / Energy bot!\n\n⚡ Buy TRX: pick a package or custom amount, pay USDT-TRC20 directly or with internal balance, delivered automatically.\n🔋 Rent TRON energy: don't burn ~6.5 TRX per USDT transfer — renting energy is cheaper. Pay TRX directly or with balance.\n\nNo TRX at all? Tap \"Buy TRX\" first. Already have some TRX? Renting energy saves more.\nCommands: /trx buy TRX, /energy rent energy, /balance, /orders, /help.",
        "help_trx": "/start main menu\n/trx buy TRX (USDT-TRC20 direct or internal balance)\n/energy rent TRON energy (TRX direct or internal balance)\n/balance check balance\n/orders recent orders\n/help help\n\nFor direct payment, send the EXACT amount including all decimals within 30 minutes — we match by amount and deliver automatically. Internal balance is optional; contact support to top up.",
        "btn_balance": "💰 My balance",
        "btn_orders": "🧾 My orders",
        "btn_help": "❓ Help",
        "insufficient_trx": "Insufficient balance (need {price} USDT).\nRestart /trx and pay USDT-TRC20 directly, or contact support to top up.",
        "energy_insufficient_trx": "Insufficient balance (need {price_usdt} USDT).\nRestart /energy and pay TRX directly, or contact support to top up.",
        "balance_info_trx": "💰 Internal balance: {balance} USDT\n\nBalance is optional — buy TRX with USDT-TRC20 direct payment, rent energy with TRX direct payment, no top-up needed. Contact support if you want to top up.",
        "orders_empty_trx": "No orders yet. Use /trx to buy TRX or /energy to rent energy.",
        "orders_header_trx": "Recent orders:",
        "query_failed": "Query failed: {error}",
    },
    "vi": {
        "welcome": "Chào mừng bạn đến với cửa hàng N6Store!\n\nNạp số dư nội bộ bằng USDT-TRC20 trong Mini App, rồi mua Telegram Premium / Stars, eSIM, phí gas và số nhận SMS dài hạn.\nHoặc nhấn \"Mua TRX\" / \"Thuê năng lượng\" để mua TRX hoặc thuê năng lượng TRON bằng số dư hoặc trả trực tiếp.\nLệnh: /trx mua TRX, /energy thuê năng lượng, /balance, /orders, /help.",
        "open_shop": "🛍️ Mở Mini App cửa hàng",
        "buy_trx": "⚡ Mua TRX",
        "choose_package": "Chọn số lượng TRX muốn mua:",
        "custom": "Số lượng tùy chỉnh",
        "custom_prompt": "Nhập số lượng TRX (1-1600):",
        "invalid_amount": "Số lượng không hợp lệ. Nhập số từ 1 đến 1600:",
        "enter_address": "Nhập địa chỉ Tron nhận TRX (bắt đầu bằng T, 34 ký tự):",
        "invalid_address": "Địa chỉ không hợp lệ (sai checksum). Vui lòng nhập lại địa chỉ Tron:",
        "quote": "Báo giá\n\nMua: {amount} TRX\nGiá: {price} USDT\nĐịa chỉ nhận: {address}\n\nChọn phương thức thanh toán:",
        "pay_balance": "💰 Trả bằng số dư",
        "pay_usdt": "💵 Trả USDT-TRC20",
        "cancel": "Hủy",
        "cancelled": "Đã hủy.",
        "confirm": "Xác nhận đơn\n\nMua: {amount} TRX\nGiá: {price} USDT\nĐịa chỉ nhận: {address}\nThanh toán: {method}",
        "confirm_btn": "✅ Xác nhận",
        "back_btn": "⬅️ Quay lại",
        "method_balance": "Số dư nội bộ",
        "method_usdt": "USDT-TRC20 trực tiếp",
        "quote_failed": "Báo giá thất bại: {error}\nVui lòng thử lại /trx sau.",
        "order_failed": "Đặt hàng thất bại: {error}",
        "balance_success": "✅ Thành công! {amount} TRX đang được gửi đến {address}\nĐã trả: {price} USDT, số dư còn: {balance} USDT",
        "balance_processing": "⏳ Đơn đang xử lý, {amount} TRX sẽ được gửi đến {address}\nĐã trả: {price} USDT, số dư còn: {balance} USDT\nKiểm tra /orders sau.",
        "balance_failed": "❌ Đặt hàng thất bại, tiền đã hoàn về số dư (còn {balance} USDT). Vui lòng thử lại sau.",
        "insufficient": "Số dư không đủ (cần {price} USDT).\nHãy nạp USDT-TRC20 trong Mini App trước, hoặc /trx lại và trả USDT trực tiếp.",
        "usdt_instructions": "Chuyển USDT-TRC20 đến địa chỉ dưới đây trong 30 phút:\n\nĐịa chỉ nhận:\n{pay_address}\n\nSố tiền chính xác (phải khớp từng số thập phân):\n{pay_amount} USDT\n\n⚠️ Số tiền phải ĐÚNG như trên — hệ thống nhận đơn theo số tiền. Sai số tiền sẽ không giao tự động được.\nKhi nhận được, {amount} TRX sẽ tự động gửi đến {address}. Tôi sẽ thông báo tại đây.",
        "usdt_received": "✅ Đã nhận thanh toán, đang gửi TRX…",
        "usdt_success": "✅ Thành công! {amount} TRX đã gửi đến {address}",
        "usdt_failed_paid": "⚠️ Đã nhận thanh toán nhưng giao thất bại. Tiền của bạn an toàn — vui lòng liên hệ hỗ trợ để hoàn tiền (đơn {order_id}).",
        "usdt_expired": "⌛ Đơn đã hết hạn (không thanh toán trong 30 phút). Hãy /trx lại và đừng chuyển theo số tiền cũ.",
        "usdt_timeout": "Đơn vẫn đang xử lý. Kiểm tra /orders sau hoặc liên hệ hỗ trợ (đơn {order_id}).",
        "rent_energy": "🔋 Thuê năng lượng",
        "energy_intro": "Thuê năng lượng TRON: đừng đốt ~6,5 TRX cho mỗi lần chuyển USDT-TRC20 — thuê năng lượng rẻ hơn.\n\nChọn gói:\n\nChưa có TRX nào? Mua trước bằng /trx rồi quay lại nhé.",
        "energy_name_transfer": "1 lần chuyển (131k năng lượng)",
        "energy_name_65k": "65.000 năng lượng / 1 giờ",
        "energy_name_131k": "131.000 năng lượng / 1 giờ",
        "energy_coming_soon": "🔋 Thuê năng lượng sắp ra mắt!\nTrong lúc chờ, bạn có thể mua TRX bằng /trx.",
        "energy_enter_address": "Nhập địa chỉ Tron nhận năng lượng (bắt đầu bằng T, 34 ký tự, đã kích hoạt):",
        "energy_quote": "Đơn hàng\n\nGói: {product}\nGiá: {price_trx} TRX{price_usdt_part}\nĐịa chỉ nhận: {address}\n\nChọn phương thức thanh toán:",
        "energy_usdt_part": " ≈ {price_usdt} USDT",
        "energy_pay_balance": "💰 Số dư ({price_usdt} USDT)",
        "energy_pay_trx": "⚡ Trả TRX ({price_trx} TRX)",
        "energy_confirm": "Xác nhận đơn\n\nGói: {product}\nGiá: {price}\nĐịa chỉ nhận: {address}\nThanh toán: {method}",
        "energy_method_balance": "Số dư nội bộ",
        "energy_method_trx": "TRX trực tiếp",
        "energy_balance_success": "✅ Năng lượng đã ủy quyền đến {address} — bạn chuyển USDT được rồi.\nĐã trả: {price_usdt} USDT, số dư còn: {balance} USDT",
        "energy_balance_processing": "⏳ Đang ủy quyền năng lượng, sắp đến {address}.\nĐã trả: {price_usdt} USDT, số dư còn: {balance} USDT\nKiểm tra /orders sau.",
        "energy_balance_failed": "❌ Giao thất bại, tiền đã hoàn về số dư (còn {balance} USDT). Vui lòng thử lại sau.",
        "energy_insufficient": "Số dư không đủ (cần {price_usdt} USDT).\nHãy nạp USDT-TRC20 trong Mini App trước, hoặc /energy lại và trả TRX trực tiếp.",
        "energy_rate_unavailable": "Tạm thời không trả bằng số dư được (không có tỷ giá). Vui lòng /energy lại và trả TRX trực tiếp.",
        "energy_trx_instructions": "Chuyển TRX đến địa chỉ dưới đây trong 30 phút:\n\nĐịa chỉ nhận:\n{pay_address}\n\nSố tiền chính xác (phải khớp từng số thập phân):\n{pay_amount} TRX\n\n⚠️ Số tiền phải ĐÚNG như trên — hệ thống nhận đơn theo số tiền. Sai số tiền sẽ không giao tự động được.\nKhi nhận được, năng lượng sẽ tự động ủy quyền đến {address}. Tôi sẽ thông báo tại đây.",
        "energy_received": "✅ Đã nhận thanh toán, đang ủy quyền năng lượng…",
        "energy_success": "✅ Năng lượng đã ủy quyền đến {address} — bạn chuyển USDT được rồi.",
        "energy_failed_paid": "⚠️ Đã nhận thanh toán nhưng giao thất bại. Tiền của bạn an toàn — vui lòng liên hệ hỗ trợ để hoàn tiền (đơn {order_id}).",
        "energy_expired": "⌛ Đơn đã hết hạn (không thanh toán trong 30 phút). Hãy /energy lại và đừng chuyển theo số tiền cũ.",
        "energy_timeout": "Đơn vẫn đang xử lý. Kiểm tra /orders sau hoặc liên hệ hỗ trợ (đơn {order_id}).",
        "help": "/start mở cửa hàng\n/trx mua TRX\n/energy thuê năng lượng TRON\n/balance xem số dư\n/orders đơn gần đây\n/help trợ giúp\n\nNạp tiền: USDT-TRC20 đến địa chỉ trong Mini App, gửi số tiền + mã giao dịch, chờ quản trị viên xác nhận.",
        # Bot TRX/năng lượng riêng (mode="trx")
        "welcome_trx": "Chào mừng bạn đến với bot TRX / Năng lượng!\n\n⚡ Mua TRX: chọn gói hoặc số lượng tùy chỉnh, trả USDT-TRC20 trực tiếp hoặc bằng số dư nội bộ, giao tự động.\n🔋 Thuê năng lượng TRON: đừng đốt ~6,5 TRX cho mỗi lần chuyển USDT — thuê năng lượng rẻ hơn. Trả TRX trực tiếp hoặc bằng số dư.\n\nChưa có TRX nào? Nhấn \"Mua TRX\" trước nhé. Đã có ít TRX? Thuê năng lượng tiết kiệm hơn.\nLệnh: /trx mua TRX, /energy thuê năng lượng, /balance, /orders, /help.",
        "help_trx": "/start menu chính\n/trx mua TRX (USDT-TRC20 trực tiếp hoặc số dư nội bộ)\n/energy thuê năng lượng TRON (TRX trực tiếp hoặc số dư nội bộ)\n/balance xem số dư\n/orders đơn gần đây\n/help trợ giúp\n\nKhi trả trực tiếp, hãy chuyển ĐÚNG số tiền gồm mọi số thập phân trong 30 phút — hệ thống nhận đơn theo số tiền và giao tự động. Số dư nội bộ là tùy chọn; liên hệ hỗ trợ để nạp.",
        "btn_balance": "💰 Số dư của tôi",
        "btn_orders": "🧾 Đơn hàng của tôi",
        "btn_help": "❓ Trợ giúp",
        "insufficient_trx": "Số dư không đủ (cần {price} USDT).\nHãy /trx lại và trả USDT-TRC20 trực tiếp, hoặc liên hệ hỗ trợ để nạp số dư.",
        "energy_insufficient_trx": "Số dư không đủ (cần {price_usdt} USDT).\nHãy /energy lại và trả TRX trực tiếp, hoặc liên hệ hỗ trợ để nạp số dư.",
        "balance_info_trx": "💰 Số dư nội bộ: {balance} USDT\n\nSố dư là tùy chọn — mua TRX trả USDT-TRC20 trực tiếp, thuê năng lượng trả TRX trực tiếp, không cần nạp trước. Liên hệ hỗ trợ nếu muốn nạp số dư.",
        "orders_empty_trx": "Chưa có đơn nào. Dùng /trx để mua TRX hoặc /energy để thuê năng lượng.",
        "orders_header_trx": "Đơn gần đây:",
        "query_failed": "Truy vấn thất bại: {error}",
    },
}


def _lang(update: Update) -> str:
    code = (update.effective_user.language_code or "").lower()
    if code.startswith("zh"):
        return "zh"
    if code.startswith("vi"):
        return "vi"
    return "en"


def t(update: Update, key: str, **kw) -> str:
    return I18N[_lang(update)][key].format(**kw)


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
            [InlineKeyboardButton(t(update, "buy_trx"), callback_data="trx_start"),
             InlineKeyboardButton(t(update, "rent_energy"),
                                  callback_data="energy_start")],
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
            await update.effective_message.reply_text(
                f"💰 内部余额：{me.get('balance')} USDT\n充值方式：USDT-TRC20\n收款地址：{me.get('recharge_address') or '（店主未配置）'}\n"
                "请在 Mini App「充值」页提交金额和交易哈希，管理员确认后到账。")
    except Exception as e:
        if _mode(ctx) == "trx":
            await update.effective_message.reply_text(
                t(update, "query_failed", error=str(e)))
        else:
            await update.effective_message.reply_text(f"查询失败：{e}")


async def orders(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    trx_mode = _mode(ctx) == "trx"
    try:
        data = _get("/api/user/orders?limit=10", update)
        items = data.get("items", [])
        if not items:
            await update.effective_message.reply_text(
                t(update, "orders_empty_trx") if trx_mode
                else "暂无订单，去 Mini App 下一单吧。")
            return
        lines = [f"• {o['product_code']} {o.get('plan_code') or ''}｜{o['amount']} USDT｜{o['status']}｜{o['external_order_no']}"
                 for o in items]
        header = t(update, "orders_header_trx") if trx_mode else "最近订单："
        await update.effective_message.reply_text(header + "\n" + "\n".join(lines))
    except Exception as e:
        if trx_mode:
            await update.effective_message.reply_text(
                t(update, "query_failed", error=str(e)))
        else:
            await update.effective_message.reply_text(f"查询失败：{e}")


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
    rows = [[InlineKeyboardButton(f"{n} TRX", callback_data=f"trx_pkg_{n}")
             for n in TRX_PACKAGES[:2]],
            [InlineKeyboardButton(f"{n} TRX", callback_data=f"trx_pkg_{n}")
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
                chat_id, I18N[lang]["usdt_success"].format(amount=amount, address=address))
            return
        elif st == "failed_paid":
            await ctx.bot.send_message(
                chat_id, I18N[lang]["usdt_failed_paid"].format(order_id=order_id))
            return
        elif st == "expired":
            await ctx.bot.send_message(chat_id, I18N[lang]["usdt_expired"])
            return
    await ctx.bot.send_message(
        chat_id, I18N[lang]["usdt_timeout"].format(order_id=order_id))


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
        f"{t(update, f'energy_name_{code}')} · "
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
                chat_id, I18N[lang]["energy_success"].format(address=address))
            return
        elif st == "failed_paid":
            await ctx.bot.send_message(
                chat_id, I18N[lang]["energy_failed_paid"].format(order_id=order_id))
            return
        elif st == "expired":
            await ctx.bot.send_message(chat_id, I18N[lang]["energy_expired"])
            return
    await ctx.bot.send_message(
        chat_id, I18N[lang]["energy_timeout"].format(order_id=order_id))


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

    app = Application.builder().token(token).post_init(_post_init).build()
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
