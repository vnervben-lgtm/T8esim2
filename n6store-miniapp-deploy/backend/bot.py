"""Telegram 机器人：/start 带 Mini App 按钮，/balance /orders /help。
机器人不直接调 N6Store，统一走本后端（INTERNAL_TOKEN 内部鉴权），Key 只留在后端。
运行：.venv/bin/python -m backend.bot  （需先配好 .env：TELEGRAM_BOT_TOKEN / MINI_APP_URL / INTERNAL_TOKEN）
"""
import os

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes

from .config import BOT_USERNAME, INTERNAL_TOKEN, MINI_APP_URL, TELEGRAM_BOT_TOKEN

BACKEND = os.environ.get("BACKEND_URL", "http://127.0.0.1:8000")


def _headers(user: Update):
    return {"X-Internal-Token": INTERNAL_TOKEN,
            "X-Telegram-Id": str(user.effective_user.id),
            "X-Telegram-Username": user.effective_user.username or ""}


def _get(path: str, user: Update):
    r = httpx.get(f"{BACKEND}{path}", headers=_headers(user), timeout=20)
    return r.json()


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    kb = [[InlineKeyboardButton("🛍️ 打开商店 Mini App", web_app=WebAppInfo(url=MINI_APP_URL))]]
    await update.message.reply_text(
        "欢迎来到 N6Store 商店！\n\n"
        "先在 Mini App 里用 USDT-TRC20 充值内部余额，再购买 Telegram Premium / Stars、eSIM、链上手续费和长期接码号码。\n"
        "命令：/balance 查余额，/orders 查订单，/help 帮助。",
        reply_markup=InlineKeyboardMarkup(kb))


async def balance(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        me = _get("/api/user/me", update)
        await update.message.reply_text(
            f"💰 内部余额：{me.get('balance')} USDT\n充值方式：USDT-TRC20\n收款地址：{me.get('recharge_address') or '（店主未配置）'}\n"
            "请在 Mini App「充值」页提交金额和交易哈希，管理员确认后到账。")
    except Exception as e:
        await update.message.reply_text(f"查询失败：{e}")


async def orders(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        data = _get("/api/user/orders?limit=10", update)
        items = data.get("items", [])
        if not items:
            await update.message.reply_text("暂无订单，去 Mini App 下一单吧。")
            return
        lines = [f"• {o['product_code']} {o.get('plan_code') or ''}｜{o['amount']} USDT｜{o['status']}｜{o['external_order_no']}"
                 for o in items]
        await update.message.reply_text("最近订单：\n" + "\n".join(lines))
    except Exception as e:
        await update.message.reply_text(f"查询失败：{e}")


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start 打开商店\n/balance 查内部余额\n/orders 查最近订单\n/help 帮助\n\n"
        "充值：USDT-TRC20，转到 Mini App 显示的地址，提交金额+交易哈希，等管理员确认。")


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("请先在 .env 里填 TELEGRAM_BOT_TOKEN（@BotFather 获取）")
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("orders", orders))
    app.add_handler(CommandHandler("help", help_cmd))
    print(f"Bot running as @{BOT_USERNAME or '?'} — Mini App: {MINI_APP_URL}")
    app.run_polling()


if __name__ == "__main__":
    main()
