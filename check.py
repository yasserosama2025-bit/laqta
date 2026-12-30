#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""لقطة — فحص عروض المتاجر من سيرفر مجاني (GitHub Actions).

بيجيب صفحة العروض من كل متجر، يستخرج المنتجات والأسعار، ويكتب:
  prices.json   المنتجات + حالة كل متجر
  status.json   حالة المتاجر بس (صغير، بيتقرا بسرعة)

قواعد ثابتة:
- لو متجر فشل، بيتسجل ok=false في status، ومنتجاته مش بتتحط في prices.json.
- لو كل المتاجر فشلت، prices.json مش بيتمسح ولا بيتكتب فاضي: بيفضل زي ما هو
  عشان التطبيق ما يقراش "كل حاجة اختفت".
"""
import gzip
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

UA_BOT = "LaqtaOffersBot/1.0 (+https://github.com/yasserosama2025-bit/laqta)"
UA_BROWSER = ("Mozilla/5.0 (Linux; Android 14; SM-A155F) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36")
TIMEOUT = 45
PER_STORE_CAP = 12
MIN_OK_STORES = 3   # أقل من كده منكتبش ملف جديد: الملف القديم أحسن من ملف ناقص

STORES = [
    {"id": "amazon", "name": "أمازون مصر", "kind": "amazon", "ua": "browser",
     "url": "https://www.amazon.eg/deals",
     "alt_url": "https://www.amazon.eg/gp/goldbox"},
    {"id": "noon", "name": "نون", "kind": "noon", "ua": "browser",
     "url": "https://www.noon.com/egypt-ar/home-and-kitchen/appliances-deals/"},
    {"id": "jumia", "name": "جوميا", "kind": "jumia", "ua": "bot",
     "url": "https://www.jumia.com.eg/ar/deals/"},
    {"id": "carrefour", "name": "كارفور مصر", "kind": "carrefour", "ua": "browser",
     "url": "https://www.carrefouregypt.com/mafegy/ar/c/promo-big-discounts"},
    {"id": "raya", "name": "راية شوب", "kind": "raya",
     "url": "https://api-rayashop.global.ssl.fastly.net/graphql",
     "site": "https://www.rayashop.com/ar/"},
]


# ---------- helpers ----------

AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch(url, data=None, headers=None, ua=None, tries=3):
    """GET/POST مع إعادة محاولة واحدة. بيرجع (status, text)."""
    hdrs = {
        "User-Agent": ua or UA_BOT,
        "Accept-Language": "ar-EG,ar;q=0.9,en;q=0.8",
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    }
    if headers:
        hdrs.update(headers)
    last = (0, "")
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return r.status, raw.decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "ignore")
            except Exception:
                pass
            last = (e.code, body)
        except Exception as e:  # noqa: BLE001
            last = (0, "%s: %s" % (type(e).__name__, e))
        if attempt < tries - 1:
            time.sleep(5)
    return last


def num(txt):
    """'5,027.00 جنيه' -> 5027.0 ; بيرجع None لو مفيش رقم."""
    if not txt:
        return None
    txt = txt.translate(AR_DIGITS)
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)", txt)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def clean(txt):
    txt = re.sub(r"<[^>]+>", " ", txt or "")
    txt = (txt.replace("&amp;", "&").replace("&quot;", '"')
              .replace("&#39;", "'").replace("&nbsp;", " ")
              .replace("&lt;", "<").replace("&gt;", ">"))
    return re.sub(r"\s+", " ", txt).strip()


def item_id(store, url):
    return hashlib.sha1(("%s|%s" % (store, url)).encode("utf-8")).hexdigest()[:16]


def make_item(store, title, url, price, site=None, old=None):
    if not title or not price or price <= 0:
        return None
    if url.startswith("/") and site:
        url = site.rstrip("/") + url
    item = {
        "id": item_id(store, url),
        "store": store,
        "title": title[:160],
        "url": url,
        "price": round(float(price), 2),
        "currency": "EGP",
        "in_stock": True,
        "ok": True,
        "checked_at": now(),
    }
    # السعر القديم بيتكتب بس لو الصفحة نفسها فيها سعر مشطوب. مفيش استنتاج.
    item["old_price"] = round(float(old), 2) if (old and old > price) else None
    return item


# ---------- per-store parsers ----------
def parse_noon(html):
    """نون: كل منتج في بلوك يبدأ بـ catalog_sku جوه بيانات الصفحة."""
    out, seen = [], set()
    parts = html.split('catalog_sku:"')[1:]
    for part in parts:
        seg = part.split('catalog_sku:"')[0][:2500]
        sku = seg.split('"', 1)[0]
        base = re.search(r'[,{]sku:"([^"]{3,40})"', seg)
        if base:
            sku = base.group(1)
        n = re.search(r'name:"([^"]{5,200})"', seg)
        # لازم الفاصلة قبل url عشان ما نلقطش image_url
        u = re.search(r'[,{]url:"([^"]{5,200})"', seg)
        sp = re.search(r'sale_price:(\d+(?:\.\d+)?)', seg)
        pp = re.search(r'\bprice:(\d+(?:\.\d+)?)', seg)
        price = sp.group(1) if sp else (pp.group(1) if pp else None)
        if not (sku and n and u and price):
            continue
        slug = u.group(1)
        # الـslug لازم يكون جزء مسار، مش رابط كامل ولا صورة
        if "://" in slug or "/" in slug:
            continue
        url = "https://www.noon.com/egypt-ar/%s/%s/p/" % (slug, sku)
        if url in seen:
            continue
        seen.add(url)
        reg = pp.group(1) if pp else None
        it = make_item("noon", clean(n.group(1)), url, float(price),
                       old=float(reg) if reg else None)
        if it:
            out.append(it)
    return out


def parse_carrefour(html):
    """كارفور: لينك المنتج + السعر بعد علامة EGP جوه نفس الكارت."""
    out, seen = [], set()
    for m in re.finditer(r'href="(/mafegy/ar/[^"]*?/p/\d+)[^"]*"[^>]*>(.*?)</a>', html, re.S):
        url = "https://www.carrefouregypt.com" + m.group(1)
        if url in seen:
            continue
        seen.add(url)
        title = clean(m.group(2))
        w = html[m.end():m.end() + 1500]
        p = re.search(r'EGP</span><span[^>]*>([\d.,]+)', w)
        o = re.search(r'EGP</span><span[^>]*>[\d.,]+</span><div[^>]*>([\d.,]+)<', w)
        it = make_item("carrefour", title, url, num(p.group(1)) if p else None,
                       old=num(o.group(1)) if o else None)
        if it:
            out.append(it)
    return out




def parse_amazon(html):
    out = []
    for m in re.finditer(r'href="([^"]*?/dp/([A-Z0-9]{10})[^"]*)"', html):
        url = "https://www.amazon.eg" + m.group(1) if m.group(1).startswith("/") else m.group(1)
        url = re.sub(r"\?.*$", "", url)
        window = html[m.start():m.start() + 4000]
        t = re.search(r'dcl-product-title[^>]*>\s*<span>(.*?)</span>', window, re.S)
        if not t:
            t = re.search(r'<img[^>]+alt="([^"]{10,})"', window)
        p = re.search(r'a-offscreen">([^<]{1,40})<', window)
        if not p:
            p = re.search(r'a-price-whole">([\d,\.]+)', window)
        price = num(p.group(1)) if p else None
        it = make_item("amazon", clean(t.group(1)) if t else "", url, price)
        if it:
            out.append(it)
    return out


def parse_jumia(html):
    out = []
    for m in re.finditer(r'<article class="prd[^"]*">(.*?)</article>', html, re.S):
        blk = m.group(1)
        a = re.search(r'href="([^"]+\.html)"', blk)
        n = re.search(r'class="name[^"]*">([^<]+)<', blk)
        p = re.search(r'class="prc[^"]*">([^<]+)<', blk)
        o = re.search(r'class="old">([^<]+)<', blk)
        if not (a and n and p):
            continue
        url = a.group(1)
        if url.startswith("/"):
            url = "https://www.jumia.com.eg" + url
        it = make_item("jumia", clean(n.group(1)), url, num(p.group(1)),
                       old=num(o.group(1)) if o else None)
        if it:
            out.append(it)
    return out


def parse_raya(status, body):
    """Magento GraphQL: منتجات بأسعارها."""
    try:
        data = json.loads(body)
        items = data["data"]["products"]["items"]
    except Exception:
        return []
    out = []
    for p in items:
        try:
            mp = p["price_range"]["minimum_price"]
            price = mp["final_price"]["value"]
            old = (mp.get("regular_price") or {}).get("value")
        except Exception:
            price, old = None, None
        url = "https://www.rayashop.com/ar/" + (p.get("url_key") or "")
        it = make_item("raya", clean(p.get("name", "")), url, price, old=old)
        if it:
            out.append(it)
    return out


def parse_generic(html, store, link_re, site):
    """لينكات المنتجات + نافذة حواليها: العنوان من alt/title، السعر بأقرب رقم بجنيه."""
    out, seen = [], set()
    for m in re.finditer(link_re, html):
        url = m.group(1)
        if url in seen:
            continue
        seen.add(url)
        window = html[m.start():m.start() + 2500]
        t = (re.search(r'<img[^>]+alt="([^"]{8,200})"', window)
             or re.search(r'title="([^"]{8,200})"', window)
             or re.search(r'aria-label="([^"]{8,200})"', window))
        p = (re.search(r'"price"\s*:\s*"?([\d.]+)', window)
             or re.search(r'"sale_price"\s*:\s*"?([\d.]+)', window)
             or re.search(r"([\d][\d,]*(?:\.\d+)?)\s*(?:جنيه|ج\.م|EGP|LE)", window))
        it = make_item(store, clean(t.group(1)) if t else "", url,
                       num(p.group(1)) if p else None, site)
        if it:
            out.append(it)
    return out



def note_for(status, items):
    """ملاحظة قصيرة بالمصري تظهر للمستخدم لو المتجر فشل. مفيش تفاصيل تقنية هنا."""
    if items:
        return ""
    if status == 0:
        return "مش عارف يوصل للمتجر"
    if status in (401, 403):
        return "المتجر رفض القراءة"
    if status == 404:
        return "الصفحة مش موجودة"
    if status >= 500:
        return "المتجر مرجعش رد"
    return "الصفحة مفيهاش أسعار"



def select(items, cap):
    """يرتّب بالخصم (لو معروف) وياخد شريحة بتتغيّر كل دورة عشان المجموعة تتبدّل."""
    if not items:
        return []
    uniq = {}
    for it in items:
        uniq.setdefault(it["id"], it)
    ranked = list(uniq.values())

    def disc(it):
        old = it.get("old_price")
        if old and old > it["price"] > 0:
            return 1 - it["price"] / old
        return -1

    ranked.sort(key=lambda i: (-disc(i), i["price"]))
    # لو عندنا خصومات كفاية، الدورة تلف حوالين المخفّض بس
    discounted = [i for i in ranked if i.get("old_price")]
    pool = discounted if len(discounted) >= cap else ranked
    out = pool[:cap]
    if len(pool) > cap:
        bucket = int(time.time() // 900)
        off = (bucket * cap) % len(pool)
        doubled = pool + pool
        out = doubled[off:off + cap]
    return out



STATE_FILE = "state.json"
DROP_CAP = 20


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f).get("items", {})
    except Exception:
        return {}


def find_drops(pool, prev):
    """الخصم الحقيقي: نفس المنتج بنفس الـid، إحنا شفناه بسعر، وبعدين شفناه أرخص.
    مش بنقارن بسعر المتجر المشطوب، ولا بنعتبر اختفاء منتج وظهور غيره خصم."""
    drops, seen = [], set()
    for it in pool:
        old = prev.get(it["id"])
        if not old or it["id"] in seen:
            continue
        try:
            before = float(old["price"])
        except Exception:
            continue
        pct = (before - it["price"]) / before if before else 0
        amount = before - it["price"]
        # تنفيس الضوضاء: فرق أقل من ١٪ وأقل من ٥ جنيه مش "نزل السعر" بالنسباله
        if pct < 0.01 and amount < 5:
            continue
        if before > it["price"] > 0:
            d = dict(it)
            d["prev_price"] = round(before, 2)
            d["prev_seen_at"] = old.get("seen_at", "")
            drops.append(d)
            seen.add(it["id"])
    drops.sort(key=lambda d: (-(d["prev_price"] - d["price"]) / d["prev_price"],
                              d["prev_seen_at"]), reverse=False)
    return drops[:DROP_CAP]


def update_state(prev, pool):
    keep = dict(prev)
    cutoff = time.time() - 14 * 86400
    for it in pool:
        keep[it["id"]] = {"price": it["price"], "seen_at": it["checked_at"]}
    # تنضيف: نشيل اللي مشفناهوش من ١٤ يوم، وبحد أقصى ٣٠٠٠ مدخل
    pruned = {}
    for k, v in keep.items():
        try:
            ts = datetime.strptime(v["seen_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc).timestamp()
        except Exception:
            ts = time.time()
        if ts >= cutoff:
            pruned[k] = v
    if len(pruned) > 3000:
        newest = sorted(pruned.items(), key=lambda kv: kv[1]["seen_at"], reverse=True)[:3000]
        pruned = dict(newest)
    return pruned


# ---------- main ----------

def check_store(s):
    sid = s["id"]
    started = now()
    ua_main = UA_BOT if s.get("ua") == "bot" else UA_BROWSER
    ua_alt = UA_BROWSER if s.get("ua") == "bot" else UA_BOT
    if s["kind"] == "raya":
        body = json.dumps({
            "query": "{products(filter:{price:{from:\"1\",to:\"1000000\"}},"
                     "pageSize:120,sort:{price:ASC}){total_count items{name url_key "
                     "price_range{minimum_price{final_price{value currency} "
                     "regular_price{value}}}}}}"
        }).encode("utf-8")
        status, text = fetch(s["url"], data=body, ua=ua_main,
                             headers={"Content-Type": "application/json"})
        items = parse_raya(status, text) if status == 200 else []
    else:
        hdrs = None
        if sid == "amazon":
            hdrs = {
                "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                           "image/avif,image/webp,*/*;q=0.8"),
                "Accept-Language": "ar-EG,ar;q=0.9,en-US;q=0.8,en;q=0.7",
                "Upgrade-Insecure-Requests": "1",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-User": "?1",
                "Referer": "https://www.amazon.eg/",
                "Cache-Control": "no-cache",
            }
        status, text = fetch(s["url"], ua=ua_main, headers=hdrs,
                             tries=4 if sid == "amazon" else 3)
        if status != 200:
            # بعض المتاجر بتبلوك يوزر-إيجنت وبتسمح بواحد تاني
            st2, text2 = fetch(s["url"], ua=ua_alt)
            if st2 == 200:
                status, text = st2, text2
        if s["kind"] == "amazon":
            items = parse_amazon(text)
        elif s["kind"] == "jumia":
            items = parse_jumia(text)
        elif s["kind"] == "noon":
            items = parse_noon(text)
        elif s["kind"] == "carrefour":
            items = parse_carrefour(text)
        elif s["kind"] == "generic":
            items = parse_generic(text, sid, s["link_re"], s.get("site", ""))
        else:
            items = []
        if not items and s.get("alt_url"):
            st2, t2 = fetch(s["alt_url"], ua=ua_main, headers=hdrs,
                            tries=4 if sid == "amazon" else 3)
            if st2 == 200:
                more = (parse_amazon(t2) if sid == "amazon"
                        else parse_generic(t2, sid, s.get("link_re", ""), s.get("site", "")))
                if more:
                    items, status, text = more, st2, t2

    total = len(items)
    pool = items
    items = select(items, PER_STORE_CAP)
    ok = status == 200 and len(items) > 0
    note = note_for(status, items)
    return {
        "store": sid,
        "name": s["name"],
        "ok": ok,
        "http": status,
        "items": len(items),
        "note": note,
        "checked_at": now(),
        "started_at": started,
    }, items, pool


def main():
    products, stores, pools = [], [], []
    for s in STORES:
        try:
            st, items, pool = check_store(s)
            pools.extend(pool)
        except Exception as e:  # noqa: BLE001
            st, items = {"store": s["id"], "name": s["name"], "ok": False,
                         "http": 0, "items": 0,
                         "note": "حصل خطأ في الفحص",
                         "checked_at": now()}, []
        stores.append(st)
        products.extend(items)
        print("%-10s ok=%-5s http=%-4s items=%-3s %s"
              % (st["store"], st["ok"], st["http"], st["items"], st["note"]))

    status = {"updated_at": now(), "schema": 1, "stores": stores}
    with open("status.json", "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=1)

    prev_state = load_state()
    drops = find_drops(pools, prev_state)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"updated_at": now(), "items": update_state(prev_state, pools)},
                  f, ensure_ascii=False)
    print("خصومات اتأكدنا منها: %d" % len(drops))

    ok_stores = [s for s in stores if s["ok"]]
    if len(ok_stores) < MIN_OK_STORES:
        # دورة ناقصة: منكتبش prices.json ناقص، الملف القديم يفضل زي ما هو
        print("متاجر ناجحة %d من %d — prices.json سايب زي ما هو"
              % (len(ok_stores), len(stores)))
        return 0

    out = {
        "updated_at": now(),
        "schema": 1,
        "products": products,
        "drops": drops,
        "stores": stores,
        "stores_ok": len(ok_stores),
        "stores_total": len(stores),
    }
    with open("prices.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("كتبنا %d منتج من %d/%d متجر" % (len(products), len(ok_stores), len(stores)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
