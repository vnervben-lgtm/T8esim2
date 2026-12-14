"""独立 TRX/能量专用机器人入口（与商店机器人 @T8esim_bot 分开的一个机器人）。

只做 /trx 买 TRX 币 + /energy 租波场能量（+ /balance /orders /help），
无商店 Mini App；后端、内部余额、订单与商店机器人共用同一套。
启用步骤：在 @BotFather 新建机器人 -> 把 token 填入环境变量 TRX_BOT_TOKEN
（Railway 变量，不要发聊天里、不要提交 git）-> start.sh 检测到该变量后
会在同容器里多起一个本进程；变量留空则不启动，现有服务不受影响。
命令菜单（默认 + zh/vi/en）在启动时自动配置，见 backend/bot.py 的 COMMANDS。
运行：.venv/bin/python -m backend.bot_trx
"""
from .bot import build_application
from .config import TRX_BOT_TOKEN


def main():
    if not TRX_BOT_TOKEN:
        print("TRX_BOT_TOKEN 未配置，独立 TRX/能量机器人不启动。"
              "在 @BotFather 新建机器人后，把 token 填入 TRX_BOT_TOKEN 环境变量再运行。")
        return
    app = build_application(TRX_BOT_TOKEN, "trx")
    print("TRX/energy bot running (mode=trx)")
    app.run_polling()


if __name__ == "__main__":
    main()
