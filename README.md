# MADEN 独立站日报 → 飞书机器人

每天定点：拉 Shopify 数据 + 截图(PC3+移动3) → 拼一张飞书卡片(前表格/后6图)发给你。

## 一、Shopify 自建 App（拿 token）
后台 → Settings → Develop apps → Create an app → Admin API scopes 勾：
`read_products`、`read_orders`、`read_reports` → Install → 复制 `shpat_...`。

## 二、飞书自建应用（拿 App ID/Secret + 开权限）
开发者后台 https://open.feishu.cn → 创建企业自建应用 → 拿 **App ID / App Secret**。
权限管理开通：
- `im:message`（以应用身份发消息）
- `im:resource`（上传图片）
- 发给你本人：把你加入应用「可用范围」，CONFIG 用 `RECEIVE_ID_TYPE=email` + 你的飞书邮箱；
  或发到群：把机器人拉进群，用群的 `chat_id`，`RECEIVE_ID_TYPE=chat_id`。
- 启用「机器人」能力。
- 改完权限要 **发布版本** 才生效。
（国际版 Lark：CONFIG 里 FEISHU_BASE 改 https://open.larksuite.com）

## 三、改 CONFIG
- `RECEIVE_ID` / `RECEIVE_ID_TYPE`：收报告的人或群
- `TARGET_TOTAL`：应上计划数（0=暂时显示当前数，你后面改）
- `YDAY_BASIS`：昨日上品口径，默认 `created`（按产品创建时间）

## 四、定时跑（你自己设时间）
本地 / NAS：
```
pip install -r requirements.txt
python -m playwright install chromium
export $(grep -v '^#' .env | xargs)
python daily_report.py
```
群晖「任务计划」或 crontab 设你要的时间即可。
GitHub Actions 也行：把 3 个密钥设为 Secret，改 workflow 里 cron(UTC)。

## 先测一次
手动跑一遍，飞书收到卡片 = 成功。截图白屏就把脚本里 `wait_for_timeout(2500)` 调大。
