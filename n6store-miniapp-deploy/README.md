# N6Store Mini App + 机器人 + 后端脚手架

Telegram Mini App + Bot + 后端（Python FastAPI），全量接入 N6Store API（文档 https://ttrx.io/api-docs ，v1.08）。
**流程：用户先在本站用 USDT-TRC20 充值内部余额 → 再用内部余额下单 → 后端用店主 N6 钱包向 N6Store 下单发货。**

## 目录结构

```
n6store-miniapp/
├── README.md                 本说明
├── .env.example              配置模板（复制为 .env 后填真实值）
├── requirements.txt          Python 依赖
├── run.sh                    本地启动脚本
└── backend/
    ├── app.py                FastAPI 后端：商品/下单/钱包/充值/eSIM/接码/管理员
    ├── n6_client.py          N6Store API v1 客户端（鉴权、限流、错误码）
    ├── db.py                 SQLite：用户、内部余额、交易、订单、充值单
    ├── auth.py               Mini App initData 校验（HMAC-SHA256）
    ├── bot.py                Telegram 机器人（/start /balance /orders /help）
    ├── config.py             环境变量配置
    └── static/index.html     Mini App 前端单页（商品/充值/订单/eSIM/接码）
```

技术栈：Python 3.12 + FastAPI + httpx + python-telegram-bot + SQLite（Decimal 存 6 位小数字符串，绝不用 float）。

## 已接入的 N6Store 接口（全部）

| 类别 | 接口 |
|---|---|
| 商品与价格 | `GET /api/v1/products`（公开，60 秒缓存）、`GET /api/v1/gas/catalog`、`GET /api/v1/xiaohao/catalog` |
| 下单 | `POST /api/v1/orders`：telegram_premium（3/6/12 个月，official/lowprice）、telegram_stars（50–50000）、esim（套餐码）、gas（先报价再下单）、xiaohao / xiaohao_renew |
| 查单 | `GET /api/v1/orders/{id}?sync=true` 轮询到终态、`GET /api/v1/orders/by-external/{no}`、`GET /api/v1/orders` 列表 |
| eSIM | 用量 `POST /api/v1/usage` / `GET /api/v1/orders/{id}/usage`、续费 `POST /api/v1/renewals/options` + `POST /api/v1/renewals` |
| 长期接码 | `GET /api/v1/xiaohao/numbers`、`GET /api/v1/xiaohao/sms?after={next}`（注意保存 next 游标） |
| 钱包 | `GET /api/v1/balance`（管理员）、自动充值 `POST /api/v1/recharges` 及查询/列表 |

## 充值流程：USDT-TRC20（v1 人工确认）

1. 店主在 `.env` 里填 `RECHARGE_TRC20_ADDRESS`（自己的 TRC20 收款地址，占位符，**不要写进代码、不要公开源码时泄露**）。
2. 用户在 Mini App「充值」页看到该地址和金额输入框，向地址转 USDT-TRC20，提交金额 + 交易哈希（64 位十六进制，可先不填、到账后补）。
3. 后端 `POST /api/user/recharge-request` 存为 pending 充值单（`GET /api/user/recharges` 可查）。
4. 管理员在 Tronscan 上核对 txid、收款地址、金额一致后，调 `POST /api/admin/recharge-confirm`（需管理员 Telegram ID 在 `ADMIN_TELEGRAM_IDS` 里），内部余额到账；重复确认不会重复上账。
5. **链上自动核对（可选后续步骤）**：用 Tronscan / TronGrid API 按 txid 查交易并核对地址与金额，成功后自动确认。需填 `TRONGRID_API_KEY`；留空即不启用，仍走人工确认。脚手架未内置自动核对逻辑，需按上述第 4 步人工确认。

## 准备工作（需要用户提供的真实配置）

**不要在聊天里发真实 Key/Token；填进服务器上的 `.env` 即可。**

1. **N6 API Key**：在 Telegram 打开 N6Store 机器人 → 进入 mini-app → 菜单 → API 接入 → 生成新 Key（只显示一次，立即保存）。填入 `.env` 的 `N6_API_KEY`。
2. **Telegram 机器人**：@BotFather 新建机器人，拿到 `TELEGRAM_BOT_TOKEN`；在 BotFather 里设 Menu Button / Web App 链接为你的 Mini App 地址。
3. **域名与服务器**：一台能公网访问的服务器 + HTTPS 域名（Mini App 必须 HTTPS）。把 `MINI_APP_URL` 填成该地址，例如 `https://miniapp.example.com/`。
4. **IP 白名单（可选但建议）**：在 N6Store mini-app「API 接入 → IP 白名单」里填服务器出口 IP（服务器上跑 `curl https://ttrx.io/api/v1/ip` 可查）；留空 = 不限制。换服务器前先把新 IP 加进去。
5. **TRC20 收款地址**：店主自己的 USDT-TRC20 地址，填 `RECHARGE_TRC20_ADDRESS`。
6. **管理员 ID**：自己的 Telegram user id（@userinfobot 可查），填 `ADMIN_TELEGRAM_IDS`，用于确认充值和查看 N6 余额。
7. **INTERNAL_TOKEN**：机器人调后端用的内部 token，自己随机生成一串（`openssl rand -hex 32`）。

## 本地运行

```bash
cp .env.example .env   # 填好上面的值；本地测试可先不填 Key
bash run.sh            # 或：.venv/bin/uvicorn backend.app:app --host 0.0.0.0 --port 8000
# 另开一个终端启动机器人（需 TELEGRAM_BOT_TOKEN）：
.venv/bin/python -m backend.bot
```

本地调试鉴权：`.env` 里 `ALLOW_DEV_AUTH=1` 时，可用请求头 `X-Dev-Telegram-Id: 123456` 代替 initData；**生产必须设为 0**。

自测：
```bash
curl http://127.0.0.1:8000/api/health
curl http://127.0.0.1:8000/api/products | head -c 500   # 公开接口，无 Key 也能返回
curl http://127.0.0.1:8000/                            # Mini App 页面
```

## Mini App 界面（已按专业设计重做）

`backend/static/index.html` 为单页应用，使用 Telegram WebApp 主题变量（`--tg-theme-*`，自动跟随 Telegram 浅色/深色），移动端响应式（最大宽 520px 居中）：

- **顶部余额卡**：蓝绿渐变卡片，大字显示内部余额（USDT），下方「＋充值」「我的订单」两个按钮。
- **商品区**：分类 chips（全部 / Premium / Stars / eSIM / Gas / 接码），商品为双列圆角卡片，带彩色图标、简介、“起价 USDT”和购买按钮；维护中的商品显示维护提示且按钮禁用。
- **购买弹窗**：点购买弹出底部抽屉，选套餐、填用户名/数量/渠道，显示支付方式为内部余额，确认后下单。
- **充值页**：三步指引（复制地址转账 → 提交金额+哈希 → 管理员确认到账），TRC20 地址为虚线框 + 复制按钮，金额快捷选择（10/20/50/100），交易哈希输入框，下方是充值记录列表。
- **订单页**：订单列表带状态徽章（处理中琥珀色 / 已完成绿色 / 失败·已退款红色 / 待确认），processing 的订单有「同步状态」按钮。
- **eSIM / 接码页**：用量查询、续费查询、买号、我的号码、新短信，均以代码块展示返回结果。
- 底部固定导航栏：商店 / 充值 / 订单 / eSIM / 接码，带图标；操作成功/失败用 Toast 提示。

> 预览：本地启动后打开 http://127.0.0.1:8000/ 即可看到完整界面（需用 `ALLOW_DEV_AUTH=1` + `X-Dev-Telegram-Id` 请求头，或从 Telegram Mini App 内打开才能调需要登录的接口）。

## 本地测试结果（2026-12-06，实测通过）

- `GET /api/health` → 200，`n6_configured: false`（未填 Key 时）
- `GET /api/products`、`GET /api/gas/catalog`、`GET /api/xiaohao/catalog` → 200，返回 N6 真实在线数据（Premium 3/6/12 个月、Stars 单价 0.0156、eSIM 套餐等）
- `GET /` → 200，Mini App 页面 25,644 字节
- `POST /api/user/recharge-request`（TRC20 金额 20 USDT + 64 位哈希）→ 200，pending 充值单
- 管理员确认充值 → 200，内部余额变为 20.000000；重复确认返回“已处理过，不重复上账”
- 余额为 0 时下单 → 402 内部余额不足；有余额但未配 N6 Key 时下单 → 401 missing_api_key，且内部余额原路退回 20.000000，订单存为 failed
- 未配 Key 时调需 Key 的接口（如 xiaohao/sms）→ 401 missing_api_key，报错清晰
- 机器人无 Token 时启动 → 明确提示“请先在 .env 里填 TELEGRAM_BOT_TOKEN”
- 修复记录：沙箱代理环境的 `NO_PROXY` 含 `[::1]` 等带括号条目会让 httpx 报 `InvalidURL`；`n6_client.py` 启动时已自动清理这类条目（同时保留代理与 CA 证书环境变量）。生产服务器上一般无此问题。

## 部署到 Render（免费，推荐新手）

> 注：Render 免费版实际部署时会被要求绑信用卡验证身份（$1 临时预授权），用户已改用 Railway（见下节）。本节保留作备用方案。

项目已带好部署文件：`Dockerfile`、`start.sh`（一个容器里同时跑后端 + 机器人）、`render.yaml`（Render Blueprint）、`Procfile`（Railway/Heroku 备用）、`.dockerignore`。**没有在任何部署文件里写真实 Key/Token，全部用环境变量。**

步骤：

1. **把代码推到 GitHub**：在 GitHub 新建一个私有仓库，把 `n6store-miniapp/` 里的文件推上去。注意 `.env` 已在 `.gitignore` 里，**不要**把它推上去（真实 Key 只填在 Render 后台）。
2. **注册 Render 账号**：打开 https://render.com ，用 GitHub 账号登录即可。
3. **创建服务**：Render Dashboard → New + → Blueprint → 选择刚才的仓库，Render 会读取 `render.yaml`，创建一个免费 Web Service（Docker 部署）。
   - 也可以不用 Blueprint：New + → Web Service → 选仓库 → Runtime 选 Docker → 填 Dockerfile 路径 `./Dockerfile`。
4. **填环境变量**：Render 会提示填写标了 `sync: false` 的变量，照着 `.env.example` 一项项填：
   `N6_API_KEY`、`TELEGRAM_BOT_TOKEN`、`BOT_USERNAME`、`RECHARGE_TRC20_ADDRESS`、`ADMIN_TELEGRAM_IDS`、`TRONGRID_API_KEY`（可选，留空即可）。
   `MINI_APP_URL` 第一次先随便填（比如 `https://example.com/`），部署好之后再改。
   `INTERNAL_TOKEN` 在 Blueprint 方式下会自动生成；手动建服务时自己随机生成一串填进去。
   `ALLOW_DEV_AUTH` 保持 `0`，`DATABASE_URL` 保持 `sqlite:///./n6store.db`，`N6_BASE_URL` 保持 `https://ttrx.io`。
5. **部署**：点 Deploy，等构建完成（首次约 2–5 分钟）。部署成功后 Render 会给一个地址，例如 `https://n6store-miniapp.onrender.com`。
6. **回填 Mini App 地址**：把 Render 的地址复制下来，在 Render 服务 → Environment 里把 `MINI_APP_URL` 改成这个地址（末尾带 `/`），保存后 Render 会自动重新部署。
7. **给机器人绑 Mini App 按钮**：Telegram 里找 @BotFather → `/setmenubutton` → 选你的机器人 → 把按钮链接填成第 6 步的 Render 地址。用户点机器人左下角菜单就能打开商店了。也可以在 @BotFather 里用 `/mybots` → 选机器人 → Bot Settings → Menu Button 设置。
8. **验证**：浏览器打开 `https://你的地址.onrender.com/api/health`，看到 `{"ok":true,...}` 就是跑起来了；再打开机器人发 `/start`，点“打开商店 Mini App”。

注意事项：

- **免费版会休眠**：Render 免费实例 15 分钟没人访问会自动休眠，下一次打开要等约 30–60 秒才醒来，这是免费版的正常现象。想一直在线需升级付费版。
- **SQLite 数据会丢**：免费版文件系统是临时的，每次重新部署/重启后，`n6store.db` 里的用户余额、订单、充值记录都会丢失。**正式开卖前务必**：升级到付费版并在 `render.yaml` 里取消持久化磁盘的注释（mountPath `/data`，再把 `DATABASE_URL` 改成 `sqlite:////data/n6store.db`），或把数据库换成 PostgreSQL；同时定期备份 `n6store.db`。
- **机器人和后端在同一个容器里**：`start.sh` 会同时启动 uvicorn 和 `python -m backend.bot`，Render 上不需要另外建 Worker 服务。
- **N6 IP 白名单**：如果在 N6Store 里设置了 IP 白名单，Render 的出口 IP 会变，**不要**在免费版上设白名单，或改用固定出口 IP 的付费方案。

## 部署到 Railway（免费版，不用信用卡，当前推荐）

Render 免费版实际部署时会被要求绑信用卡验证身份（$1 临时预授权），用户选择改用 Railway。项目已带好 Railway 部署文件：`railway.json`（Docker 构建 + 健康检查 `/api/health`）、`Dockerfile`、`start.sh`（一个服务里同时跑后端 + 机器人）、`.railwayignore`、`Procfile`（双服务备用方案，一般不用）。**没有在任何部署文件里写真实 Key/Token，全部用环境变量。**

设计：**一个服务**（不是两个）。Railway 免费版每月 $5 用量额度，按服务计费；只建一个服务最省额度。`start.sh` 同时启动 uvicorn 和 `python -m backend.bot`，机器人通过 `BACKEND_URL=http://127.0.0.1:$PORT` 调本机后端，不需要跨服务配置。只有在把 web 和 worker 拆成两个服务时，才需要在 worker 上把 `BACKEND_URL` 设为 web 服务的公开地址（见 Procfile 注释）。

步骤：

1. **把代码推到 GitHub**：在 GitHub 新建一个私有仓库，把 `n6store-miniapp/` 里的文件推上去。注意 `.env` 已在 `.gitignore` 里，**不要**把它推上去（真实 Key 只填在 Railway 后台）。
   - 也可以先用我方提供的 `n6store-miniapp-deploy.zip`（不含 `.env`）解压后上传。
2. **注册 Railway 账号**：打开 https://railway.app ，用 GitHub 账号登录即可。免费版（Free plan）**不用绑信用卡**，每月 $5 用量额度。
3. **创建项目**：Railway Dashboard → New Project → Deploy from GitHub repo → 选择刚才的仓库。Railway 会读取 `railway.json`，用 Dockerfile 构建并部署一个服务。
   - 如果 Railway 没有自动识别到 Dockerfile：服务 → Settings → Build → Builder 选 Dockerfile，Dockerfile Path 填 `./Dockerfile`。
4. **填环境变量**：服务 → Variables，照着 `.env.example` 一项项填：
   `N6_API_KEY`、`N6_BASE_URL`=`https://ttrx.io`、`TELEGRAM_BOT_TOKEN`、`BOT_USERNAME`=`T8esim_bot`、`RECHARGE_TRC20_ADDRESS`、`ADMIN_TELEGRAM_IDS`、`TRONGRID_API_KEY`（可选，留空即可）、`INTERNAL_TOKEN`（自己随机生成一串，例如 `openssl rand -hex 32`，填到 Variables 里）。
   `MINI_APP_URL` 第一次先随便填（比如 `https://example.com/`），部署好之后再改。
   `ALLOW_DEV_AUTH` 保持 `0`，`DATABASE_URL` 保持 `sqlite:///./n6store.db`，`PORT` 不用填（Railway 自动注入）。
5. **生成公开域名**：服务 → Settings → Networking → Generate Domain，Railway 会给一个地址，例如 `https://n6store-miniapp-production.up.railway.app`。记下这个地址。
6. **回填 Mini App 地址**：把第 5 步的地址复制下来，在服务 → Variables 里把 `MINI_APP_URL` 改成这个地址（末尾带 `/`），保存后 Railway 会自动重新部署。
7. **给机器人绑 Mini App 按钮**：Telegram 里找 @BotFather → `/setmenubutton` → 选你的机器人 → 把按钮链接填成第 5 步的 Railway 地址。用户点机器人左下角菜单就能打开商店了。也可以在 @BotFather 里用 `/mybots` → 选机器人 → Bot Settings → Menu Button 设置。
8. **验证**：浏览器打开 `https://你的地址.up.railway.app/api/health`，看到 `{"ok":true,...}` 就是跑起来了；再打开机器人发 `/start`，点“打开商店 Mini App”。

注意事项：

- **免费版会休眠**：Railway 免费版服务在 5–10 分钟没有出站流量后会休眠，下一次访问要等一会儿才醒来，这是免费版的正常现象。想一直在线需升级付费版。
- **免费版没有自定义域名**：只能用 Railway 生成的 `*.up.railway.app` 域名，够 Telegram Mini App 用（必须是 HTTPS，Railway 自带）。
- **SQLite 数据会丢**：Railway 免费版文件系统是临时的，每次重新部署/重启后，`n6store.db` 里的用户余额、订单、充值记录都会丢失。**正式开卖前务必**：给服务挂一个 Volume（Railway → 服务 → Settings → Volumes，挂载到 `/data`，再把 `DATABASE_URL` 改成 `sqlite:////data/n6store.db`），或把数据库换成 Railway Postgres；同时定期备份 `n6store.db`。
- **机器人和后端在同一个服务里**：`start.sh` 会同时启动 uvicorn 和 `python -m backend.bot`，Railway 上不需要另外建 Worker 服务。
- **N6 IP 白名单**：如果在 N6Store 里设置了 IP 白名单，Railway 的出口 IP 会变，**不要**在免费版上设白名单，或改用固定出口 IP 的付费方案。

## 部署建议

- 服务器：任意 VPS，装 Python 3.12，用 systemd / supervisor 跑 `uvicorn backend.app:app`，前面挂 Nginx + HTTPS（Let's Encrypt）。
- 机器人：同一台服务器跑 `python -m backend.bot`（polling；量大时可改 webhook）。
- 数据库：默认 SQLite 文件 `n6store.db`；量大后可把 `db.py` 换成 PostgreSQL（金额仍用 DECIMAL(20,6)）。
- 备份：定期备份 `n6store.db`（含用户余额与订单），Key 与 `.env` 单独保管。

## 关键实现要点（已按文档实现）

- **金额**：USDT 一律 Decimal 十进制字符串（6 位小数），下单、充值、余额计算都不用 float。
- **幂等**：每笔订单生成唯一的 `external_order_no`（`U-<时间戳>-<随机>`）；超时先用 `by-external` 反查，`503 try_again` 用同一单号原样重试一次，绝不换新单号重试。
- **预扣与退款**：下单先预扣用户内部余额；N6 返回 failed/refunded 时原路退回；processing 时轮询 `?sync=true` 到终态（success/failed/refunded/partial_success）。
- **限流**：429 按 `Retry-After` 等待后重试一次；下单约 120 次/分钟/IP、每钱包约 30 次/分钟；gas/xiaohao 每分钟最多 10 单；eSIM 用量合计约 20 次/分钟。
- **商品状态**：下单前实时拉取商品，`status=disabled` 或套餐 `maintenance=true` 时拒绝下单并提示维护。
- **eSIM**：成功时 `items[0]` 带 `lpa_code` 与 `iccid`（前端需自行用 lpa_code 生成二维码）；须在购买后 45 天内激活，页面已提示。
- **接码短信**：`?after={next}` 翻页，`more=true` 时立即再取；只看 `code` 不够，认不出时看 `text`。
- **错误处理**：按 `error.code` 分支（401 missing/invalid_api_key、403 ip_not_allowed、402 insufficient_balance、400 invalid_username/quantity/plan/channel、503 under_maintenance/try_again、429 rate_limited），不依赖 message 文案。

## 还需要用户确认/提供的

- [x] N6 API Key、Telegram Bot Token、TRC20 收款地址、管理员 Telegram ID —— 已配好并验证（见 `.env`，真实值只存在 `.env` 里）
- [ ] 部署：Railway 账号 + 把代码推到 GitHub 私有仓库（见上节“部署到 Railway”，Render 因要求绑信用卡已弃用），部署后回填 `MINI_APP_URL`，再到 @BotFather 设 Menu Button
- [ ] N6 钱包充值：N6Store 钱包余额目前为 0，上线前先在 N6Store mini-app 里充值，否则下单会报余额不足
- [ ] 用户在本站充值的到账确认方式：v1 人工确认（已实现）；如要链上自动核对，需提供 TronGrid/Tronscan API Key 并确认核对规则（金额容差、确认数）
- [ ] 定价：目前按 N6 成本价原价卖；如需加价，请确认加价规则（固定加价 / 百分比 / 分商品），再改 `buy` 里的价格计算
- [ ] 支付以外的收款方式：目前只做 USDT-TRC20；如需微信/支付宝/银行卡收款，需另外说明
