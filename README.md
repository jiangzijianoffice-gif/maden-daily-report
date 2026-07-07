# MADEN 每日运营报告

这是 MADEN 的每日运营报告脚本。

脚本会拉取 Shopify 数据，生成日报内容，并通过飞书机器人发送给指定的人或群。

## 主要用途

- 汇总 Shopify 商品和订单相关数据
- 生成每日运营状态卡片
- 支持截图和图片上传到飞书
- 可通过本地任务计划或 GitHub Actions 定时运行

## 文件说明

- `daily_report.py`：日报主脚本
- `requirements.txt`：Python 依赖
- `.github/workflows/daily-report.yml`：GitHub Actions 定时任务示例

## 本地运行

```powershell
pip install -r requirements.txt
python -m playwright install chromium
python daily_report.py
```

## 必要密钥

运行前需要提供这些环境变量：

- `SHOPIFY_CLIENT_ID`
- `SHOPIFY_CLIENT_SECRET`
- `FEISHU_APP_ID`
- `FEISHU_APP_SECRET`

可选环境变量：

- `ISSUE_NOTE`：日报里的问题说明
- `GA4_PROPERTY_ID`：GA4 属性 ID
- `GA4_CREDENTIALS`：GA4 服务账号 JSON

## 安全说明

- 密钥只放在本地环境变量或 GitHub Secrets。
- 不要把 token、飞书密钥、Shopify 密钥写进代码或 README。
- 如果截图失败或页面空白，先检查网络、登录状态和脚本里的等待时间。

## Git 说明

这是私有仓库，对应 GitHub 仓库 `maden-daily-report`。
