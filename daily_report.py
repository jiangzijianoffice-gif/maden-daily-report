#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MADEN 海外独立站日报 -> 飞书机器人推送

① 上品日报：当前上品数 / 应上(默认=当前)；昨日上品数(created_at 昨日)
② 销售日报：访客/转化率(整店，单品不可追踪) ｜ 产品明细表
     列：款号 | 产品图 | 单品名称 | 销量(订购数量) | 销售额(毛销售额) | 退款率
③ 陈列日报：首页滚动3屏(PC+移动) + Shop All 页(PC+移动) + 新品页(PC+移动)
④ 解决不了的问题：预留(人工补充)

运行：python daily_report.py   (定时自行 cron)
密钥：SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET, FEISHU_APP_ID, FEISHU_APP_SECRET
"""

import os
import json
import datetime as dt
from zoneinfo import ZoneInfo

import requests

# ============================================================
# CONFIG
# ============================================================
CONFIG = {
    "STORE_DOMAIN": "047mbz-j4.myshopify.com",
    "STOREFRONT_URL": "https://www.maden365.com",
    "API_VERSION": "2025-10",
    "STORE_TIMEZONE": "America/Los_Angeles",

    "TARGET_TOTAL": 1280,       # 应上(计划)数；0=显示当前数
    "YDAY_BASIS": "created",    # 昨日上品：created / published / updated
    "TOP_N": 20,
    "SCROLL_SCREENS": 3,        # 首页滚动截图屏数

    # 陈列要截的列表页（已确认）
    "SHOPALL_PATH": "/collections/all",
    "NEW_PATH": "/collections/new-arrivals",

    "FEISHU_BASE": "https://open.feishu.cn",   # 国际版 Lark: https://open.larksuite.com
    # 收件：填了 OPEN_ID 就私聊你本人；留空则自动找机器人所在的群发。
    "OPEN_ID": "",      # 你的 open_id，形如 ou_xxxxxxxx（见 README 第4步获取）
    "CHAT_NAME": "",    # 仅当 OPEN_ID 留空、且机器人在多个群时用，填群名精确匹配
}

SHOPIFY_CLIENT_ID = os.environ.get("SHOPIFY_CLIENT_ID", "")
SHOPIFY_CLIENT_SECRET = os.environ.get("SHOPIFY_CLIENT_SECRET", "")
FEISHU_APP_ID = os.environ.get("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.environ.get("FEISHU_APP_SECRET", "")
ISSUE_NOTE = os.environ.get("ISSUE_NOTE", "").strip()   # ④ 解决不了的问题；空=暂无
GA4_PROPERTY_ID = os.environ.get("GA4_PROPERTY_ID", "").strip()      # GA4 属性ID(纯数字)
GA4_CREDENTIALS = os.environ.get("GA4_CREDENTIALS", "").strip()      # GA4 服务账号 JSON 全文

TZ = ZoneInfo(CONFIG["STORE_TIMEZONE"])
GQL_URL = f"https://{CONFIG['STORE_DOMAIN']}/admin/api/{CONFIG['API_VERSION']}/graphql.json"
FB = CONFIG["FEISHU_BASE"].rstrip("/")
_HEADERS = {"Content-Type": "application/json"}   # 运行时填入 token


def shopify_token():
    """新版 Dev Dashboard app：用 Client ID/Secret 换 24h 有效 token。"""
    r = requests.post(
        f"https://{CONFIG['STORE_DOMAIN']}/admin/oauth/access_token",
        data={"grant_type": "client_credentials",
              "client_id": SHOPIFY_CLIENT_ID,
              "client_secret": SHOPIFY_CLIENT_SECRET}, timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


# ============================================================
# Shopify
# ============================================================
def gql(query, variables=None):
    r = requests.post(GQL_URL, headers=_HEADERS,
                      json={"query": query, "variables": variables or {}}, timeout=60)
    r.raise_for_status()
    data = r.json()
    if "errors" in data:
        raise RuntimeError(data["errors"])
    return data["data"]


def products_count(query_filter):
    q = """query($q:String){ productsCount(query:$q){ count } }"""
    return gql(q, {"q": query_filter})["productsCount"]["count"]


def shopifyql_rows(ql):
    q = """
    query($q:String!){
      shopifyqlQuery(query:$q){
        tableData{ columns{ name } rows }
        parseErrors
      }
    }"""
    try:
        res = gql(q, {"q": ql})["shopifyqlQuery"]
        return ((res or {}).get("tableData") or {}).get("rows") or []
    except Exception as e:
        print("shopifyql failed:", e, "|", ql)
        return []


def listing_stats(since_dt, until_dt):
    total_active = products_count("status:active OR status:draft")   # 含草稿
    # 近 24 小时上新数
    new_cnt = products_count(
        f"created_at:>='{since_dt.isoformat()}' created_at:<'{until_dt.isoformat()}'")
    target = CONFIG["TARGET_TOTAL"] or total_active
    return {"total_now": total_active, "total_target": target, "yday_listed": new_cnt}


def ga4_summary(day):
    """用 GA4 Data API 读某一天(店铺时区)的真人访客/转化 + 渠道拆分。
    返回 dict；GA4 未配置或失败时返回 None（调用方回退到 Shopify 口径）。"""
    if not (GA4_PROPERTY_ID and GA4_CREDENTIALS):
        return None
    try:
        from google.analytics.data_v1beta import BetaAnalyticsDataClient
        from google.analytics.data_v1beta.types import (
            RunReportRequest, DateRange, Dimension, Metric)
        from google.oauth2 import service_account
    except Exception as e:
        print("GA4 库未安装:", e)
        return None
    try:
        info = json.loads(GA4_CREDENTIALS)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/analytics.readonly"])
        client = BetaAnalyticsDataClient(credentials=creds)
        d = day.isoformat()
        # 按默认渠道分组取 会话数 + 会话转化率
        req = RunReportRequest(
            property=f"properties/{GA4_PROPERTY_ID}",
            date_ranges=[DateRange(start_date=d, end_date=d)],
            dimensions=[Dimension(name="sessionDefaultChannelGroup")],
            metrics=[Metric(name="sessions"), Metric(name="sessionKeyEventRate")],
        )
        resp = client.run_report(req)
    except Exception as e:
        print("GA4 查询失败:", e)
        return None

    total_s, ss, direct = 0, 0, 0
    conv_num = 0.0
    for row in resp.rows:
        ch = (row.dimension_values[0].value or "").lower()
        s = int(float(row.metric_values[0].value or 0))
        cr = float(row.metric_values[1].value or 0)   # 0~1
        total_s += s
        conv_num += s * cr
        if any(k in ch for k in ("organic", "search", "social", "referral")):
            ss += s
        if "direct" in ch:
            direct += s
    return {
        "sessions": total_s,
        "v_search_social": ss,
        "v_direct": direct,
        "conv": f"{(conv_num / total_s * 100) if total_s else 0:.2f}%",
        "source": "GA4",
    }


def ga4_item_stats(day):
    """GA4 商品级：每个商品的浏览数(近似访客)与 浏览→购买转化率。
    返回 {商品名小写: {"views": int, "cr": "x.xx%"}}；无配置/无数据/失败 → {}。
    注：GA4 商品维度是商品名(itemName)，靠它与 Shopify 标题匹配。"""
    if not (GA4_PROPERTY_ID and GA4_CREDENTIALS):
        return {}
    try:
        from google.analytics.data_v1beta import BetaAnalyticsDataClient
        from google.analytics.data_v1beta.types import (
            RunReportRequest, DateRange, Dimension, Metric)
        from google.oauth2 import service_account
        info = json.loads(GA4_CREDENTIALS)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/analytics.readonly"])
        client = BetaAnalyticsDataClient(credentials=creds)
        d = day.isoformat()
        req = RunReportRequest(
            property=f"properties/{GA4_PROPERTY_ID}",
            date_ranges=[DateRange(start_date=d, end_date=d)],
            dimensions=[Dimension(name="itemName")],
            metrics=[Metric(name="itemsViewed"), Metric(name="itemsPurchased")],
            limit=250,
        )
        resp = client.run_report(req)
    except Exception as e:
        print("GA4 商品数据失败:", e)
        return {}
    out = {}
    for row in resp.rows:
        name = (row.dimension_values[0].value or "").strip().lower()
        if not name:
            continue
        views = int(float(row.metric_values[0].value or 0))
        purch = int(float(row.metric_values[1].value or 0))
        out[name] = {"views": views,
                     "cr": f"{(purch / views * 100) if views else 0:.2f}%"}
    return out


def sales_summary(day):
    """昨日整天(店铺时区)的整店访客/转化率 + 来源拆分 + 支付金额。
    sessions 为 Shopify 口径(含少量机器人)；GA4 有数据后由 main 切换为真人口径。
    支付金额(total_sales)恒取 Shopify。"""
    d = day.isoformat()
    out = {"sessions": "—", "conv": "—", "v_search_social": "—",
           "v_direct": "—", "pay": 0.0, "source": "Shopify"}
    # 支付金额：恒取 Shopify（无论有无 session 数据）
    pay_rows = shopifyql_rows(f"FROM sales SHOW total_sales SINCE {d} UNTIL {d}")
    if pay_rows:
        out["pay"] = float(pay_rows[0].get("total_sales") or 0)
    rows = shopifyql_rows(
        f"FROM sessions SHOW sessions, conversion_rate "
        f"GROUP BY referrer_source SINCE {d} UNTIL {d}")
    if not rows:
        return out
    tot_s, tot_conv, ss, direct = 0, 0.0, 0, 0
    for r in rows:
        src = (r.get("referrer_source") or "").lower()
        s = int(float(r.get("sessions") or 0))
        cv = float(r.get("conversion_rate") or 0)
        tot_s += s
        tot_conv += s * cv
        if src in ("search", "social"):
            ss += s
        elif src == "direct":
            direct += s
    out["sessions"] = tot_s
    out["v_search_social"] = ss
    out["v_direct"] = direct
    out["conv"] = f"{(tot_conv / tot_s * 100) if tot_s else 0:.2f}%"
    return out


def top_products(since_dt, until_dt):
    """产品明细：款号 / 图 / 名称 / 销量(订购数量) / 销售额(毛) / 退款率。"""
    agg = {}
    cursor = None
    query_str = (f"created_at:>='{since_dt.isoformat()}' "
                 f"created_at:<'{until_dt.isoformat()}'")
    q = """
    query($q:String!, $cursor:String){
      orders(first:100, query:$q, after:$cursor){
        pageInfo{ hasNextPage endCursor }
        nodes{
          lineItems(first:100){
            nodes{
              quantity
              originalTotalSet{ shopMoney{ amount } }
              product{
                id title
                featuredImage{ url }
                metafield(namespace:"custom", key:"model_number"){ value }
              }
            }
          }
          refunds{ refundLineItems(first:100){ nodes{
            subtotalSet{ shopMoney{ amount } } lineItem{ product{ id } } } } }
        }
      }
    }"""
    while True:
        data = gql(q, {"q": query_str, "cursor": cursor})["orders"]
        for o in data["nodes"]:
            for li in o["lineItems"]["nodes"]:
                p = li.get("product")
                if not p:
                    continue
                rec = agg.setdefault(p["id"], {
                    "title": p["title"],
                    "style": (p.get("metafield") or {}).get("value") or "—",
                    "image": (p.get("featuredImage") or {}).get("url"),
                    "units": 0, "sales": 0.0, "refund": 0.0})
                rec["units"] += li["quantity"]                                  # 实际订购数量
                rec["sales"] += float(li["originalTotalSet"]["shopMoney"]["amount"])  # 毛销售额
            for rf in o["refunds"]:
                for rli in rf["refundLineItems"]["nodes"]:
                    p = (rli.get("lineItem") or {}).get("product")
                    if not p:
                        continue
                    rec = agg.setdefault(p["id"], {"title": "", "style": "—",
                                                   "image": None, "units": 0,
                                                   "sales": 0.0, "refund": 0.0})
                    rec["refund"] += float(rli["subtotalSet"]["shopMoney"]["amount"])
        if data["pageInfo"]["hasNextPage"]:
            cursor = data["pageInfo"]["endCursor"]
        else:
            break
    rows = sorted(agg.values(), key=lambda r: r["sales"], reverse=True)[:CONFIG["TOP_N"]]
    for r in rows:
        r["refund_rate"] = (r["refund"] / r["sales"] * 100) if r["sales"] else 0.0
    return rows


# ============================================================
# ③ 截图：首页滚动3屏 + Shop All + 新品（PC & 移动）
# ============================================================
# 删除订阅弹窗/遮罩并恢复页面滚动（Klaviyo 等通用，不依赖按钮位置）
KILL_POPUP_JS = """
() => {
  const rm = el => { try { el.remove(); } catch(e){} };
  // 只精准删 Halo 主题的 newsletter 弹窗，绝不动其它内容
  document.querySelectorAll(
    'newsletter-popup, #halo-newsletter-popup, .halo-newsletter-popup, #halo-newsletter-message-popup'
  ).forEach(rm);
  document.body.classList.remove('newsletter-show', 'newsletter-message-show');
  document.documentElement.style.overflow = 'auto';
  document.body.style.overflow = 'auto';
}
"""


def _kill_popups(page):
    try:
        page.evaluate(KILL_POPUP_JS)
    except Exception:
        pass


def _preload_lazy(page, vh):
    """整页慢滚一遍，触发图片懒加载，再回顶部。"""
    try:
        h = page.evaluate("document.body.scrollHeight") or vh
        y = 0
        while y < h and y < vh * 15:
            page.evaluate(f"window.scrollTo(0, {y})")
            page.wait_for_timeout(450)
            y += vh
        page.wait_for_timeout(800)
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(600)
    except Exception:
        pass


def take_screenshots(out_dir):
    from playwright.sync_api import sync_playwright
    base = CONFIG["STOREFRONT_URL"].rstrip("/")
    home = base + "/"
    pages = {"shopall": base + CONFIG["SHOPALL_PATH"], "new": base + CONFIG["NEW_PATH"]}
    n = CONFIG["SCROLL_SCREENS"]
    devices = {
        "pc": {"viewport": {"width": 1440, "height": 900}},
        "mb": {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 3,
               "is_mobile": True,
               "user_agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                              "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                              "Version/16.0 Mobile/15E148 Safari/604.1")},
    }
    paths = {}
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", args=["--no-sandbox"])
        except Exception:
            browser = p.chromium.launch(args=["--no-sandbox"])   # 云端用自带 chromium
        for tag, opts in devices.items():
            ctx = browser.new_context(**opts)
            # 预先种"已关闭"cookie，Halo 弹窗加载时直接不弹
            try:
                ctx.add_cookies([{"name": "newsletter-popup", "value": "closed",
                                  "domain": "www.maden365.com", "path": "/"}])
            except Exception as e:
                print("set cookie failed:", e)
            page = ctx.new_page()
            vh = opts["viewport"]["height"]
            # 首页滚动 n 屏
            try:
                page.goto(home, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(3500)
                _kill_popups(page)            # 关弹窗
                _preload_lazy(page, vh)       # 预滚动触发懒加载
                for i in range(n):
                    page.evaluate(f"window.scrollTo(0, {i * vh})")
                    page.wait_for_timeout(1500)
                    _kill_popups(page)        # 防止弹窗再现
                    fp = os.path.join(out_dir, f"{tag}_home_{i+1}.png")
                    page.screenshot(path=fp)
                    paths[f"{tag}_home_{i+1}"] = fp
            except Exception as e:
                print(f"screenshot {tag} home failed:", e)
            # Shop All / 新品 首屏
            for name, url in pages.items():
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_timeout(3500)
                    _kill_popups(page)
                    _preload_lazy(page, vh)
                    page.evaluate("window.scrollTo(0, 0)")
                    page.wait_for_timeout(800)
                    _kill_popups(page)
                    fp = os.path.join(out_dir, f"{tag}_{name}.png")
                    page.screenshot(path=fp)
                    paths[f"{tag}_{name}"] = fp
                except Exception as e:
                    print(f"screenshot {tag} {name} failed:", e)
            ctx.close()
        browser.close()
    return paths


# ============================================================
# 飞书
# ============================================================
def feishu_token():
    r = requests.post(f"{FB}/open-apis/auth/v3/tenant_access_token/internal",
                      json={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET},
                      timeout=30).json()
    if r.get("code") != 0:
        raise RuntimeError(f"飞书 token 失败: {r}")
    return r["tenant_access_token"]


def resolve_target(token):
    """返回 (receive_id, id_type)。OPEN_ID 优先私聊，否则自动找群。"""
    if CONFIG.get("OPEN_ID"):
        return CONFIG["OPEN_ID"], "open_id"
    return feishu_chat_id(token), "chat_id"


def feishu_chat_id(token):
    """自动找机器人所在的群，返回 chat_id（无需手填任何 id）。"""
    r = requests.get(f"{FB}/open-apis/im/v1/chats",
                     headers={"Authorization": f"Bearer {token}"},
                     params={"page_size": 50}, timeout=30).json()
    items = (r.get("data") or {}).get("items") or []
    if not items:
        raise RuntimeError("机器人不在任何群里：先建一个群并把这个机器人加进去")
    want = CONFIG.get("CHAT_NAME")
    if want:
        for c in items:
            if c.get("name") == want:
                return c["chat_id"]
        raise RuntimeError("未找到群「%s」；机器人所在群: %s"
                           % (want, ", ".join(c.get("name", "") for c in items)))
    return items[0]["chat_id"]


def feishu_upload(token, name, data):
    r = requests.post(f"{FB}/open-apis/im/v1/images",
                      headers={"Authorization": f"Bearer {token}"},
                      data={"image_type": "message"},
                      files={"image": (name, data)}, timeout=60).json()
    if r.get("code") != 0:
        print("图片上传失败:", name, r)
        return None
    return r["data"]["image_key"]


def upload_screenshots(token, shots):
    keys = {}
    for k, fp in shots.items():
        with open(fp, "rb") as f:
            keys[k] = feishu_upload(token, f"{k}.png", f.read())
    return keys


def upload_product_thumbs(token, top):
    for r in top:
        url = r.get("image")
        if not url:
            continue
        thumb = url + ("&" if "?" in url else "?") + "width=200"
        data = None
        for attempt in range(3):                      # 偶发 SSL/网络失败重试
            try:
                data = requests.get(thumb, timeout=30).content
                break
            except Exception as e:
                print(f"thumb retry {attempt+1}:", e)
        if data:
            r["img_key"] = feishu_upload(token, "thumb.webp", data)


def build_card(listing, sales, top, img_keys, report_date):
    gap = listing["total_now"] - listing["total_target"]
    sign = "+" if gap >= 0 else ""

    elements = [
        {"tag": "div", "text": {"tag": "lark_md", "content":
            f"**① 上品日报**\n"
            f"当前上品数 / 应上：**{listing['total_now']}** / {listing['total_target']} ({sign}{gap})\n"
            f"近 24 小时上新：**{listing['yday_listed']}**"}},
        {"tag": "hr"},
        {"tag": "div", "text": {"tag": "lark_md", "content":
            f"**② 销售日报（昨日 · 美西时间）**\n"
            f"整店访客 **{sales['sessions']}** ｜ 整店转化率 **{sales['conv']}** ｜ "
            f"支付金额 **${sales.get('pay', 0):,.1f}**"
            f"{'（GA4·真人）' if sales.get('source') == 'GA4' else ''}"}},
        {"tag": "note", "elements": [{"tag": "lark_md", "content":
            "注：欧盟地区受隐私政策（GDPR）限制，部分访客未计入 GA4 统计，"
            "可能导致转化率失真，相关数据仅供参考。"}]},
        {"tag": "div", "text": {"tag": "lark_md",
            "content": f"**产品明细（按销售额 Top {CONFIG['TOP_N']}）**"}},
    ]

    if not top:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "_昨日无销售_"}})
    for r in top:
        txt = {"tag": "div", "text": {"tag": "lark_md", "content":
               f"**款号：{r['style']}**\n{r['title']}\n"
               f"访客数 {r.get('visitors','—')} ｜ 转化率 {r.get('item_cr','—')} ｜ "
               f"销量 {r['units']} ｜ 销售额 ${r['sales']:.2f} ｜ 退款率 {r['refund_rate']:.1f}%"}}
        if r.get("img_key"):
            elements.append({
                "tag": "column_set", "flex_mode": "none",
                "columns": [
                    {"tag": "column", "width": "72px", "vertical_align": "center",
                     "elements": [{"tag": "img", "img_key": r["img_key"], "mode": "fit_horizontal",
                                   "alt": {"tag": "plain_text", "content": r["style"]}}]},
                    {"tag": "column", "width": "weighted", "weight": 1,
                     "vertical_align": "center", "elements": [txt]},
                ]})
        else:
            elements.append(txt)

    # ③ 陈列
    elements.append({"tag": "hr"})
    elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "**③ 陈列日报**"}})
    n = CONFIG["SCROLL_SCREENS"]

    def add_img(key, caption):
        k = img_keys.get(key)
        if k:
            elements.append({"tag": "img", "img_key": k,
                             "alt": {"tag": "plain_text", "content": caption},
                             "title": {"tag": "lark_md", "content": caption}})

    for tag, name in (("pc", "PC"), ("mb", "移动")):
        elements.append({"tag": "div", "text": {"tag": "lark_md",
                         "content": f"**{name} · 首页（滑动 {n} 屏）**"}})
        for i in range(1, n + 1):
            add_img(f"{tag}_home_{i}", f"{name} 首页第{i}屏")
    elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "**销量排序（Shop All）**"}})
    add_img("pc_shopall", "PC 销量排序")
    add_img("mb_shopall", "移动 销量排序")
    elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "**新品排序（New Arrivals）**"}})
    add_img("pc_new", "PC 新品排序")
    add_img("mb_new", "移动 新品排序")

    # ④ 预留
    elements.append({"tag": "hr"})
    elements.append({"tag": "div", "text": {"tag": "lark_md", "content":
                     f"**④ 解决不了的问题**\n{ISSUE_NOTE or '暂无'}"}})

    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "blue",
                   "title": {"tag": "plain_text", "content": f"MADEN 独立站日报 · {report_date}"}},
        "elements": elements,
    }


def feishu_send_card(token, receive_id, id_type, card):
    r = requests.post(
        f"{FB}/open-apis/im/v1/messages",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        params={"receive_id_type": id_type},
        json={"receive_id": receive_id, "msg_type": "interactive",
              "content": json.dumps(card)},
        timeout=30).json()
    if r.get("code") != 0:
        raise RuntimeError(f"飞书发送失败: {r}")
    print(f"飞书已发送 -> {id_type}", receive_id)


def main():
    _HEADERS["X-Shopify-Access-Token"] = shopify_token()   # 换 Shopify token

    # 上品：滚动过去 24 小时
    now_utc = dt.datetime.now(dt.timezone.utc)
    since_24h = now_utc - dt.timedelta(hours=24)

    # 销售/访客：美西店铺时间的“昨天”整天
    now_store = dt.datetime.now(TZ)
    yesterday = (now_store - dt.timedelta(days=1)).date()
    day_since = dt.datetime.combine(yesterday, dt.time.min, tzinfo=TZ)
    day_until = day_since + dt.timedelta(days=1)
    label = f"{yesterday}（美西）"

    print("① 上品(近24h) ..."); listing = listing_stats(since_24h, now_utc)
    print("② 销售(整店·昨日) ...")
    sh = sales_summary(yesterday)
    ga = ga4_summary(yesterday)
    if ga and ga.get("sessions") and ga["sessions"] > 0:
        sales = ga                          # GA4 有真人数据 → 用 GA4
        sales["pay"] = sh.get("pay", 0.0)   # 支付金额恒取 Shopify
    else:
        sales = sh                          # GA4 暂无数据(这两天) → 用 Shopify 口径
    print("② 销售(产品·昨日) ...")
    top = top_products(day_since, day_until)
    items_ga = ga4_item_stats(yesterday)    # GA4 商品级访客/转化（无数据则空 → 显示"—"）
    for r in top:
        m = items_ga.get((r.get("title") or "").strip().lower())
        r["visitors"] = m["views"] if m else "—"
        r["item_cr"] = m["cr"] if m else "—"
    print("③ 截图 ...")
    out_dir = "/tmp/maden_shots"; os.makedirs(out_dir, exist_ok=True)
    shots = take_screenshots(out_dir)

    token = feishu_token()
    receive_id, id_type = resolve_target(token)
    upload_product_thumbs(token, top)
    img_keys = upload_screenshots(token, shots)
    card = build_card(listing, sales, top, img_keys, label)
    feishu_send_card(token, receive_id, id_type, card)


if __name__ == "__main__":
    main()
