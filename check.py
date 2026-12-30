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

STORES = [
    {"id": "amazon", "name": "أمازون مصر", "kind": "amazon", "ua": "browser",
     "url": "https://www.amazon.eg/deals"},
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


def make_item(store, title, url, price, site=None):
    if not title or not price or price <= 0:
        return None
    if url.startswith("/") and site:
        url = site.rstrip("/") + url
    return {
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


# ---------- per-store parsers ----------
def parse_noon(html):
    """نون: كل منتج في بلوك يبدأ بـ catalog_sku جوه بيانات الصفحة."""
    out, seen = [], set()
    parts = html.split('catalog_sku:"')[1:]
    for part in parts:
        seg = part.split('catalog_sku:"')[0][:2500]
        sku = seg.split('"', 1)[0]
        base = re.search(r'sku:"([^"]{3,40})"', seg)
        if base:
            sku = base.group(1)
        n = re.search(r'name:"([^"]{5,200})"', seg)
        u = re.search(r'url:"([^"]{5,200})"', seg)
        sp = re.search(r'sale_price:(\d+(?:\.\d+)?)', seg)
        pp = re.search(r'\bprice:(\d+(?:\.\d+)?)', seg)
        price = sp.group(1) if sp else (pp.group(1) if pp else None)
        if not (sku and n and u and price):
            continue
        url = "https://www.noon.com/egypt-ar/%s/%s/p/" % (u.group(1), sku)
        if url in seen:
            continue
        seen.add(url)
        it = make_item("noon", clean(n.group(1)), url, float(price))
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
        it = make_item("carrefour", title, url, num(p.group(1)) if p else None)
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
        if not (a and n and p):
            continue
        url = a.group(1)
        if url.startswith("/"):
            url = "https://www.jumia.com.eg" + url
        it = make_item("jumia", clean(n.group(1)), url, num(p.group(1)))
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
            price = p["price_range"]["minimum_price"]["final_price"]["value"]
        except Exception:
            price = None
        url = "https://www.rayashop.com/ar/" + (p.get("url_key") or "")
        it = make_item("raya", clean(p.get("name", "")), url, price)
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


# ---------- main ----------

def check_store(s):
    sid = s["id"]
    started = now()
    ua_main = UA_BOT if s.get("ua") == "bot" else UA_BROWSER
    ua_alt = UA_BROWSER if s.get("ua") == "bot" else UA_BOT
    if s["kind"] == "raya":
        body = json.dumps({
            "query": "{products(search:\"\",pageSize:%d){items{name sku url_key "
                     "price_range{minimum_price{final_price{value currency}}}}}}"
                     % (PER_STORE_CAP * 2)
        }).encode("utf-8")
        status, text = fetch(s["url"], data=body, ua=ua_main,
                             headers={"Content-Type": "application/json"})
        items = parse_raya(status, text) if status == 200 else []
        note = "" if items else "GraphQL رجع %s: %s" % (status, text[:160])
    else:
        status, text = fetch(s["url"], ua=ua_main,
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
        else:
            items = parse_generic(text, sid, s["link_re"], s.get("site", ""))
        note = "" if items else "اتفتحت %s بايت لكن مفيش منتجات مستخرجة" % len(text)

    ok = status == 200 and len(items) > 0
    return {
        "store": sid,
        "name": s["name"],
        "ok": ok,
        "http": status,
        "items": len(items[:PER_STORE_CAP]),
        "note": note,
        "checked_at": now(),
        "started_at": started,
    }, items[:PER_STORE_CAP]


def main():
    products, stores = [], []
    for s in STORES:
        try:
            st, items = check_store(s)
        except Exception as e:  # noqa: BLE001
            st, items = {"store": s["id"], "name": s["name"], "ok": False,
                         "http": 0, "items": 0,
                         "note": "%s: %s" % (type(e).__name__, e),
                         "checked_at": now()}, []
        stores.append(st)
        products.extend(items)
        print("%-10s ok=%-5s http=%-4s items=%-3s %s"
              % (st["store"], st["ok"], st["http"], st["items"], st["note"]))

    status = {"updated_at": now(), "schema": 1, "stores": stores}
    with open("status.json", "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=1)

    ok_stores = [s for s in stores if s["ok"]]
    if not products:
        # مفيش أي حاجة اتجابت: منكتبش prices.json فاضي
        print("كل المتاجر فشلت — prices.json سايب زي ما هو")
        return 0

    out = {
        "updated_at": now(),
        "schema": 1,
        "products": products,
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
