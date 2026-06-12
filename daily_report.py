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
import re
import unicodedata
from difflib import SequenceMatcher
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
EMPTY_VALUE = "—"


def norm_text(value):
    text = unicodedata.normalize("NFKD", str(value or "")).lower()
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def norm_id(value):
    text = str(value or "").strip()
    if not text:
        return ""
    return text.rsplit("/", 1)[-1].lower()


def id_keys(value):
    text = str(value or "").strip()
    if not text or text.lower() in {"(not set)", "not set", "undefined", "null"}:
        return set()
    last = norm_id(text)
    simple = re.sub(r"[^a-z0-9]+", "-", last.lower()).strip("-")
    keys = {simple} if simple else set()
    keys.update(re.findall(r"\d{5,}", text))
    return keys


def money(value):
    return float(value or 0)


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
    """用 GA4 Data API 读某一天(店铺时区)的真人访客/转化。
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
        # 整店“访客”用 activeUsers；转化率用购买专用 purchaserConversionRate。
        # 不用 sessions / userKeyEventRate，避免把访问次数或其它关键事件混进来。
        req = RunReportRequest(
            property=f"properties/{GA4_PROPERTY_ID}",
            date_ranges=[DateRange(start_date=d, end_date=d)],
            metrics=[
                Metric(name="activeUsers"),
                Metric(name="purchaserConversionRate"),
                Metric(name="ecommercePurchases"),
                Metric(name="sessions"),
            ],
        )
        resp = client.run_report(req)
    except Exception as e:
        print("GA4 查询失败:", e)
        return None

    if not resp.rows:
        return None
    row = resp.rows[0]
    users = int(float(row.metric_values[0].value or 0))
    cr = float(row.metric_values[1].value or 0)   # 0~1
    purchases = int(float(row.metric_values[2].value or 0))
    sessions = int(float(row.metric_values[3].value or 0))
    print(
        f"GA4 summary date={day.isoformat()} "
        f"activeUsers={users} sessions={sessions} "
        f"ecommercePurchases={purchases} purchaserConversionRate={cr}"
    )
    return {
        "sessions": users,
        "v_search_social": "—",
        "v_direct": "—",
        "conv": f"{cr * 100:.2f}%",
        "source": "GA4",
    }


def ga4_item_stats(day):
    if not (GA4_PROPERTY_ID and GA4_CREDENTIALS):
        return []
    try:
        from google.analytics.data_v1beta import BetaAnalyticsDataClient
        from google.analytics.data_v1beta.types import (
            RunReportRequest, DateRange, Dimension, Metric, OrderBy)
        from google.oauth2 import service_account
        info = json.loads(GA4_CREDENTIALS)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/analytics.readonly"])
        client = BetaAnalyticsDataClient(credentials=creds)
    except Exception as e:
        print("GA4 商品数据初始化失败:", e)
        return []

    d = day.isoformat()

    def run_report(dim_names):
        req = RunReportRequest(
            property=f"properties/{GA4_PROPERTY_ID}",
            date_ranges=[DateRange(start_date=d, end_date=d)],
            dimensions=[Dimension(name=name) for name in dim_names],
            metrics=[
                Metric(name="activeUsers"),
                Metric(name="purchaseToViewRate"),
                Metric(name="itemsViewed"),
                Metric(name="itemsPurchased"),
            ],
            order_bys=[OrderBy(
                metric=OrderBy.MetricOrderBy(metric_name="activeUsers"),
                desc=True,
            )],
            limit=1000,
        )
        return client.run_report(req)

    resp = None
    last_error = None
    used_dim_names = ()
    for dim_names in (("itemId", "itemName"), ("itemId",), ("itemName",)):
        try:
            resp = run_report(dim_names)
            used_dim_names = dim_names
            break
        except Exception as e:
            last_error = e
            if len(dim_names) > 1:
                print("GA4 商品 ID 维度不可用，改用商品名匹配:", e)
    if resp is None:
        print("GA4 商品数据失败:", last_error)
        return []

    agg = {}
    for row in resp.rows:
        dims = {
            name: (row.dimension_values[i].value or "").strip()
            for i, name in enumerate(used_dim_names)
        }
        name = dims.get("itemName", "")
        item_id = dims.get("itemId", "")
        if not (name or item_id):
            continue
        users = int(float(row.metric_values[0].value or 0))
        purchase_to_view = float(row.metric_values[1].value or 0)   # 0~1，购买用户 / 浏览用户
        views = int(float(row.metric_values[2].value or 0))
        units_purchased = int(float(row.metric_values[3].value or 0))
        if users <= 0:
            continue
        item_keys = id_keys(item_id)
        key = sorted(item_keys)[0] if item_keys else norm_text(name)
        rec = agg.setdefault(key, {
            "title": name or item_id,
            "ga4_item_id": item_id,
            "ga4_item_keys": set(),
            "visitors": 0,
            "purchasers": 0.0,
            "item_views": 0,
            "items_purchased": 0,
            "_best_visitors": -1,
        })
        rec["ga4_item_keys"].update(item_keys)
        rec["visitors"] += users
        rec["purchasers"] += users * purchase_to_view
        rec["item_views"] += views
        rec["items_purchased"] += units_purchased
        if users > rec["_best_visitors"]:
            rec["title"] = name or rec["title"]
            rec["ga4_item_id"] = item_id or rec["ga4_item_id"]
            rec["_best_visitors"] = users

    rows = sorted(agg.values(), key=lambda r: r["visitors"], reverse=True)
    for r in rows:
        r["item_cr"] = f"{(r['purchasers'] / r['visitors'] * 100) if r['visitors'] else 0:.2f}%"
        r.pop("_best_visitors", None)
    return rows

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

# ============================================================
# 产品明细：销量优先 Top20（无销量按访客）；GA4 补访客/转化
# ============================================================
def shopify_product_catalog():
    catalog = {"products": [], "by_id": {}, "by_title": {}}
    cursor = None
    q = """
    query($cursor:String){
      products(first:250, after:$cursor, query:"status:active OR status:draft"){
        pageInfo{ hasNextPage endCursor }
        nodes{
          id title handle
          featuredImage{ url }
          metafield(namespace:"custom", key:"model_number"){ value }
          variants(first:100){
            nodes{ id sku }
          }
        }
      }
    }"""
    while True:
        data = gql(q, {"cursor": cursor})["products"]
        for p in data["nodes"]:
            title = p.get("title") or ""
            style = (p.get("metafield") or {}).get("value") or EMPTY_VALUE
            product = {
                "id": p.get("id"),
                "title": title,
                "title_key": norm_text(title),
                "style": style,
                "image": (p.get("featuredImage") or {}).get("url"),
                "ids": set(),
            }
            for raw in (p.get("id"), p.get("handle"), style):
                product["ids"].update(id_keys(raw))
            for v in ((p.get("variants") or {}).get("nodes") or []):
                for raw in (v.get("id"), v.get("sku")):
                    product["ids"].update(id_keys(raw))
            catalog["products"].append(product)
            if product["title_key"]:
                catalog["by_title"][product["title_key"]] = product
            for key in product["ids"]:
                catalog["by_id"][key] = product
        if data["pageInfo"]["hasNextPage"]:
            cursor = data["pageInfo"]["endCursor"]
        else:
            break
    return catalog


def sales_product_stats(since_dt, until_dt):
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
                    "id": p["id"],
                    "title": p["title"],
                    "style": (p.get("metafield") or {}).get("value") or EMPTY_VALUE,
                    "image": (p.get("featuredImage") or {}).get("url"),
                    "units": 0, "sales": 0.0, "refund": 0.0})
                rec["units"] += li["quantity"]
                rec["sales"] += money(li["originalTotalSet"]["shopMoney"]["amount"])
            for rf in o["refunds"]:
                for rli in rf["refundLineItems"]["nodes"]:
                    p = (rli.get("lineItem") or {}).get("product")
                    if not p:
                        continue
                    rec = agg.setdefault(p["id"], {"id": p["id"], "title": "",
                                                   "style": EMPTY_VALUE,
                                                   "image": None, "units": 0,
                                                   "sales": 0.0, "refund": 0.0})
                    rec["refund"] += money(rli["subtotalSet"]["shopMoney"]["amount"])
        if data["pageInfo"]["hasNextPage"]:
            cursor = data["pageInfo"]["endCursor"]
        else:
            break

    by_id, by_title = {}, {}
    for rec in agg.values():
        rec["refund_rate"] = (rec["refund"] / rec["sales"] * 100) if rec["sales"] else 0.0
        for key in id_keys(rec.get("id")):
            by_id[key] = rec
        title_key = norm_text(rec.get("title"))
        if title_key:
            by_title[title_key] = rec
    return {"rows": list(agg.values()), "by_id": by_id, "by_title": by_title}


def match_shopify_product(item, catalog):
    item_ids = item.get("ga4_item_keys") or id_keys(item.get("ga4_item_id"))
    for item_id in item_ids:
        if item_id in catalog["by_id"]:
            return catalog["by_id"][item_id]
    if item_ids:
        return None

    title_key = norm_text(item.get("title"))
    if not title_key:
        return None
    if title_key in catalog["by_title"]:
        return catalog["by_title"][title_key]

    best, best_score = None, 0.0
    for product in catalog["products"]:
        score = SequenceMatcher(None, title_key, product["title_key"]).ratio()
        if score > best_score:
            best, best_score = product, score
    return best if best_score >= 0.90 else None


def build_top_sales_first(items_ga, catalog, sales_index):
    """榜单规则：有销量的按销量从高到低排最前（并列比销售额、再比访客）；
    无销量的排在后面，按 GA4 访客数降序。昨日卖了但 GA4 没匹配上的产品也强制进榜。"""
    grouped = {}
    unmatched = []
    ordered = sorted(items_ga, key=lambda r: r.get("visitors", 0), reverse=True)
    for item in ordered:
        product = match_shopify_product(item, catalog)
        if not product:
            if len(unmatched) < 8:
                raw_id = item.get("ga4_item_id") or EMPTY_VALUE
                raw_name = item.get("title") or EMPTY_VALUE
                unmatched.append(
                    f"id={ascii(raw_id)[1:-1]} name={ascii(raw_name)[1:-1]} views={item.get('visitors', 0)}"
                )
            continue

        product_key = product.get("id") or product.get("title_key")
        row = grouped.setdefault(product_key, {
            "title": product.get("title") or item.get("title") or EMPTY_VALUE,
            "style": product.get("style") or EMPTY_VALUE,
            "image": product.get("image"),
            "units": 0,
            "sales": 0.0,
            "refund_rate": 0.0,
            "visitors": 0,
            "purchasers": 0.0,
            "item_cr": EMPTY_VALUE,
            "product_ids": product.get("ids", set()),
        })
        row["visitors"] += item.get("visitors", 0)
        row["purchasers"] += item.get("purchasers", 0.0)

    if unmatched:
        print("GA4 商品未匹配 Shopify，已跳过:", "；".join(unmatched))

    # 1) 先给所有 GA4 行挂上昨日销量（先不截断，避免有销量的被访客排序挤掉）
    rows = list(grouped.values())
    used_sales = set()
    for row in rows:
        sale = None
        for key in row.get("product_ids", set()):
            sale = sales_index["by_id"].get(key)
            if sale:
                break
        if not sale:
            sale = sales_index["by_title"].get(norm_text(row.get("title")))
        if sale:
            used_sales.add(id(sale))
            row["units"] = sale.get("units", 0)
            row["sales"] = sale.get("sales", 0.0)
            row["refund_rate"] = sale.get("refund_rate", 0.0)
            if row["style"] == EMPTY_VALUE:
                row["style"] = sale.get("style", EMPTY_VALUE)
            row["image"] = row["image"] or sale.get("image")

    # 2) 昨日卖了、但 GA4 里没出现/没匹配上的产品，也必须进榜
    for sale in sales_index["rows"]:
        if id(sale) in used_sales:
            continue
        if sale.get("units", 0) <= 0 and sale.get("sales", 0.0) <= 0:
            continue   # 纯退款等记录不进榜
        rows.append({
            "title": sale.get("title") or EMPTY_VALUE,
            "style": sale.get("style") or EMPTY_VALUE,
            "image": sale.get("image"),
            "units": sale.get("units", 0),
            "sales": sale.get("sales", 0.0),
            "refund_rate": sale.get("refund_rate", 0.0),
            "visitors": 0,
            "purchasers": 0.0,
        })

    # 3) 排序：有销量的在前(销量↓→销售额↓→访客↓)；无销量的在后(按访客↓)
    rows.sort(key=lambda r: (
        1 if r.get("units", 0) > 0 else 0,
        r.get("units", 0),
        r.get("sales", 0.0),
        r.get("visitors", 0) or 0,
    ), reverse=True)
    rows = rows[:CONFIG["TOP_N"]]

    # 4) 收尾：算单品转化率；GA4 没数的访客/转化显示 "—"
    for row in rows:
        v = row.get("visitors", 0) or 0
        if v > 0:
            row["item_cr"] = f"{(row.get('purchasers', 0.0) / v * 100):.2f}%"
        else:
            row["item_cr"] = EMPTY_VALUE
            row["visitors"] = EMPTY_VALUE
        row.pop("purchasers", None)
        row.pop("product_ids", None)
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


BAD_PAGE_MARKERS = (
    "there was a problem loading this website",
    "try refreshing the page",
    "if the site still doesn't load",
)


def _page_has_storefront_error(page):
    try:
        text = (page.locator("body").inner_text(timeout=2000) or "").lower()
        return any(marker in text for marker in BAD_PAGE_MARKERS)
    except Exception:
        return True


def _warm_scroll_to(page, y, vh):
    """慢慢滚到目标位置，给懒加载图片一点时间，但不做整页长距离预滚。"""
    try:
        steps = sorted(set([0, max(0, y - vh), y]))
        for pos in steps:
            page.evaluate(f"window.scrollTo(0, {pos})")
            page.wait_for_timeout(900)
            _kill_popups(page)
        page.wait_for_timeout(1200)
    except Exception:
        pass


def _capture_view(page, url, y, vh, fp, label, attempts=3):
    for attempt in range(1, attempts + 1):
        try:
            resp = page.goto(url, wait_until="load", timeout=70000)
            if resp and resp.status >= 400:
                raise RuntimeError(f"storefront HTTP {resp.status}")
            page.wait_for_timeout(2500)
            _kill_popups(page)
            if _page_has_storefront_error(page):
                raise RuntimeError("storefront error page after goto")

            _warm_scroll_to(page, y, vh)
            if _page_has_storefront_error(page):
                raise RuntimeError("storefront error page after scroll")

            page.screenshot(path=fp)
            return True
        except Exception as e:
            print(f"screenshot retry {attempt}/{attempts} {label}:", e)
            try:
                page.goto("about:blank", wait_until="load", timeout=10000)
            except Exception:
                pass
            page.wait_for_timeout(2000 * attempt)
    print(f"screenshot skipped {label}: storefront did not render cleanly")
    return False


def take_screenshots(out_dir):
    from playwright.sync_api import sync_playwright
    base = CONFIG["STOREFRONT_URL"].rstrip("/")
    home = base + "/"
    pages = {"shopall": base + CONFIG["SHOPALL_PATH"], "new": base + CONFIG["NEW_PATH"]}
    n = CONFIG["SCROLL_SCREENS"]
    devices = {
        "pc": {"viewport": {"width": 1440, "height": 900},
               "user_agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) "
                              "Chrome/125.0.0.0 Safari/537.36")},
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
            ctx = browser.new_context(
                **opts,
                locale="en-US",
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
                ignore_https_errors=True,
            )
            # 预先种"已关闭"cookie，Halo 弹窗加载时直接不弹
            try:
                ctx.add_cookies([{"name": "newsletter-popup", "value": "closed",
                                  "domain": "www.maden365.com", "path": "/"}])
            except Exception as e:
                print("set cookie failed:", e)
            page = ctx.new_page()
            vh = opts["viewport"]["height"]
            # 首页滚动 n 屏
            for i in range(n):
                fp = os.path.join(out_dir, f"{tag}_home_{i+1}.png")
                ok = _capture_view(page, home, i * vh, vh, fp, f"{tag} home {i+1}")
                if ok:
                    paths[f"{tag}_home_{i+1}"] = fp
            # Shop All / 新品 首屏
            for name, url in pages.items():
                fp = os.path.join(out_dir, f"{tag}_{name}.png")
                ok = _capture_view(page, url, 0, vh, fp, f"{tag} {name}")
                if ok:
                    paths[f"{tag}_{name}"] = fp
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
            "注：欧盟受隐私政策限制，转化率不准确，仅供参考。"}]},
        {"tag": "div", "text": {"tag": "lark_md",
            "content": f"**产品明细（按销量 Top {CONFIG['TOP_N']}，无销量按访客）**"}},
    ]

    if not top:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "_昨日无销量，且 GA4 暂无商品级访客数据_"}})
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

    # 销售/访客：美西店铺时间的"昨天"整天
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
    print("② 销售(产品·销量优先Top20·昨日) ...")
    items_ga = ga4_item_stats(yesterday)    # GA4 商品级访客/转化（补访客数 + 排无销量部分）
    catalog = shopify_product_catalog()
    sales_index = sales_product_stats(day_since, day_until)
    top = build_top_sales_first(items_ga, catalog, sales_index)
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
