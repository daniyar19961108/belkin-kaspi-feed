#!/usr/bin/env python3
"""
Сборка XML-прайс-листа Kaspi для Belkin kz. Запускается GitHub Actions каждые 30 минут.

  * цены и названия — файл prices.csv в этом репозитории (Code, Name, Price)
  * остатки PP12    — фид поставщика Asbis (sku = Code, без учёта регистра)
  * остатки PP7     — мой склад: Google-таблица «Belkin kz — остатки PP7» (Code, Name, Qty)
                      минус заказы Kaspi со склада PP7, созданные после «Даты пересчёта» из таблицы

Если таблица или API Kaspi недоступны, остатки PP7 берутся из прошлого фида (не обнуляются).
Токен API Kaspi — секрет KASPI_TOKEN в настройках репозитория.

Если фид Asbis недоступен или подозрительно мал, скрипт падает и старый фид остаётся на месте.
Только стандартная библиотека Python.
"""
import csv
import datetime as dt
import json
import urllib.parse
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

PRICES_FILE = os.environ.get("PRICES_FILE", "prices.csv")
ASBIS_URL = os.environ.get("ASBIS_URL", "https://wsptech.mktx.io/storage/feeds/asbis.xml")
OUTPUT_FILE = os.environ.get("OUTPUT_FILE", "kaspi_feed.xml")
MY_STOCK_URL = os.environ.get(
    "MY_STOCK_URL",
    "https://docs.google.com/spreadsheets/d/1SRWGCgYMA5DEEtSWIV9AUhwUhXx4MKxlraWf2X2F7vE"
    "/export?format=csv&gid=1152302557",
)

COMPANY = "Belkin kz"
MERCHANT_ID = "30487443"
BRAND = "Belkin"
KASPI_TOKEN = os.environ.get("KASPI_TOKEN", "").strip()
KASPI_API = "https://kaspi.kz/shop/api/v2"
SOLD_FILE = os.environ.get("SOLD_FILE", "pp7_sold.csv")
NOT_SOLD = {"CANCELLED", "RETURNED"}   # эти заказы не уменьшают остаток
ORDER_STATES = ["NEW", "SIGN_REQUIRED", "PICKUP", "DELIVERY", "KASPI_DELIVERY", "ARCHIVE"]
MAX_DAYS_BACK = 120

STORE = "PP12"     # склад Asbis
MY_STORE = "PP7"   # мой склад
MIN_PRICE_ROWS = 10
MIN_SUPPLIER_OFFERS = int(os.environ.get("MIN_SUPPLIER_OFFERS", "1000"))
ALMATY = dt.timezone(dt.timedelta(hours=5))


def fetch(url, src, tries=3):
    if os.path.exists(url):
        with open(url, "rb") as f:
            return f.read()
    req = urllib.request.Request(url, headers={"User-Agent": "belkin-kaspi-feed"})
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except Exception as e:
            last = e
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"Не удалось скачать {src}: {last}")


def to_int(v):
    s = re.sub(r"[^\d\-]", "", str(v or ""))
    return int(s) if s not in ("", "-") else None


def norm(code):
    return str(code or "").strip().upper()


def read_prices():
    items = {}
    with open(PRICES_FILE, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            code = norm(r.get("Code"))
            price = to_int(r.get("Price"))
            if not code or not price or price <= 0:
                continue
            items[code] = {"name": (r.get("Name") or "").strip() or code, "price": price}
    if len(items) < MIN_PRICE_ROWS:
        raise RuntimeError(f"В prices.csv всего {len(items)} товаров с ценой: фид не обновлён.")
    return items


def read_asbis():
    root = ET.fromstring(fetch(ASBIS_URL, "фид Asbis"))
    stock = {}
    for offer in root.iter():
        if not offer.tag.endswith("offer"):
            continue
        qty = 0
        for a in offer.iter():
            if a.tag.endswith("availability") and a.get("available") in ("yes", "да"):
                qty += to_int(a.get("stockCount")) or 1
        code = norm(offer.get("sku"))
        stock[code] = stock.get(code, 0) + qty
    if len(stock) < MIN_SUPPLIER_OFFERS:
        raise RuntimeError(f"В фиде Asbis всего {len(stock)} товаров: фид не обновлён.")
    return stock


def parse_date(v):
    s = str(v or "").strip()
    for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt).replace(tzinfo=ALMATY)
        except ValueError:
            pass
    return None


def read_sheet():
    text = fetch(MY_STOCK_URL, "Google-таблицу PP7").decode("utf-8-sig")
    rows = list(csv.DictReader(text.splitlines()))
    if not rows or "Code" not in rows[0] or "Qty" not in rows[0]:
        raise RuntimeError("в таблице нет колонок Code и Qty (доступ по ссылке закрыт?)")
    stock = {}
    for r in rows:
        code = norm(r.get("Code"))
        qty = to_int(r.get("Qty")) or 0
        if code and qty > 0:
            stock[code] = stock.get(code, 0) + qty
    since = parse_date(rows[0].get("Дата пересчёта"))
    return stock, since


def kaspi_get(path, params=None):
    url = KASPI_API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={
        "X-Auth-Token": KASPI_TOKEN,
        "Content-Type": "application/vnd.api+json",
        "Accept": "application/vnd.api+json",
        "User-Agent": "belkin-kaspi-feed",
    })
    last = None
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"API Kaspi не ответил ({path}): {last}")


def entry_code(entry):
    """Артикул продавца в позиции заказа."""
    offer = (entry.get("attributes") or {}).get("offer") or {}
    if offer.get("code"):
        return offer["code"]
    # запасной путь: товар позиции -> товар продавца
    prod = kaspi_get(f"/orderentries/{entry['id']}/product").get("data") or {}
    if prod.get("id"):
        mp = kaspi_get(f"/masterproducts/{prod['id']}/merchantProduct").get("data") or {}
        return (mp.get("attributes") or {}).get("code", "")
    return ""


def sold_from_pp7(since):
    """Сколько штук каждого артикула ушло в заказах со склада PP7 после даты since."""
    point = f"{MERCHANT_ID}_{MY_STORE}"
    now = dt.datetime.now(ALMATY)
    since = max(since, now - dt.timedelta(days=MAX_DAYS_BACK))
    sold, orders, seen = {}, [], set()
    start = since
    while start < now:
        end = min(start + dt.timedelta(days=14), now)
        for state in ORDER_STATES:
            page = 0
            while True:
                data = kaspi_get("/orders", {
                    "page[number]": page, "page[size]": 100,
                    "filter[orders][state]": state,
                    "filter[orders][creationDate][$ge]": int(start.timestamp() * 1000),
                    "filter[orders][creationDate][$le]": int(end.timestamp() * 1000),
                })
                batch = data.get("data") or []
                for o in batch:
                    a = o.get("attributes") or {}
                    if o["id"] in seen or a.get("pickupPointId") != point or a.get("status") in NOT_SOLD:
                        continue
                    seen.add(o["id"])
                    for e in kaspi_get(f"/orders/{o['id']}/entries").get("data") or []:
                        code = norm(entry_code(e))
                        qty = int((e.get("attributes") or {}).get("quantity") or 0)
                        if code and qty:
                            sold[code] = sold.get(code, 0) + qty
                            orders.append((a.get("code", ""), a.get("status", ""), code, qty,
                                           dt.datetime.fromtimestamp(a.get("creationDate", 0) / 1000, ALMATY)
                                           .strftime("%Y-%m-%d %H:%M")))
                if len(batch) < 100:
                    break
                page += 1
        start = end
    return sold, orders


def read_my_stock(items):
    """Остаток PP7 = таблица − заказы Kaspi с PP7 после даты пересчёта. При сбое — прошлый фид."""
    try:
        stock, since = read_sheet()
    except Exception as e:
        print(f"ВНИМАНИЕ: не удалось прочитать таблицу {MY_STORE} ({e}); остатки {MY_STORE} взяты из прошлого фида.")
        return previous_stock(MY_STORE)
    unknown = [c for c in stock if c not in items]
    if unknown:
        print(f"В таблице {MY_STORE} есть артикулы, которых нет в prices.csv (пропущены):", ", ".join(unknown))
    if not since:
        print(f"В таблице не заполнена «Дата пересчёта»: заказы не вычитаются, {MY_STORE} = таблица.")
        return stock
    if not KASPI_TOKEN:
        print(f"ВНИМАНИЕ: нет секрета KASPI_TOKEN; остатки {MY_STORE} взяты из прошлого фида.")
        return previous_stock(MY_STORE)
    try:
        sold, orders = sold_from_pp7(since)
    except Exception as e:
        print(f"ВНИМАНИЕ: {e}; остатки {MY_STORE} взяты из прошлого фида.")
        return previous_stock(MY_STORE)
    with open(SOLD_FILE, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Заказ", "Статус", "Code", "Кол-во", "Создан"])
        w.writerows(sorted(orders, key=lambda r: r[4]))
    print(f"Заказов с {MY_STORE} после {since:%d.%m.%Y %H:%M}: {len({o[0] for o in orders})}, "
          f"штук: {sum(sold.values())}")
    result = {}
    for code in set(stock) | set(sold):
        left = stock.get(code, 0) - sold.get(code, 0)
        if left < 0:
            print(f"  {code}: продано больше, чем было в таблице ({stock.get(code, 0)} − {sold[code]}), ставлю 0")
        if left > 0:
            result[code] = left
    return result


def previous_stock(store):
    stock = {}
    if not os.path.exists(OUTPUT_FILE):
        return stock
    root = ET.parse(OUTPUT_FILE).getroot()
    for offer in root.iter():
        if not offer.tag.endswith("offer"):
            continue
        for a in offer.iter():
            if a.tag.endswith("availability") and a.get("storeId") == store and a.get("available") == "yes":
                stock[norm(offer.get("sku"))] = to_int(a.get("stockCount")) or 1
    return stock


def availability(store, qty):
    if qty > 0:
        return f'<availability available="yes" storeId="{store}" stockCount="{qty}"/>'
    return f'<availability available="no" storeId="{store}"/>'


def build(items, stock, my_stock):
    now = dt.datetime.now(ALMATY).strftime("%Y-%m-%d %H:%M")
    out = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<kaspi_catalog date="{now}" xmlns="kaspiShopping" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xsi:schemaLocation="kaspiShopping http://kaspi.kz/kaspishopping.xsd">',
        f"  <company>{escape(COMPANY)}</company>",
        f"  <merchantid>{escape(MERCHANT_ID)}</merchantid>",
        "  <offers>",
    ]
    for code, it in items.items():
        out += [
            f"    <offer sku={quoteattr(code)}>",
            f"      <model>{escape(it['name'])}</model>",
            f"      <brand>{BRAND}</brand>",
            "      <availabilities>",
            "        " + availability(STORE, stock.get(code, 0)),
            "        " + availability(MY_STORE, my_stock.get(code, 0)),
            "      </availabilities>",
            f"      <price>{it['price']}</price>",
            "    </offer>",
        ]
    out += ["  </offers>", "</kaspi_catalog>", ""]
    return "\n".join(out)


def main():
    items = read_prices()
    stock = read_asbis()
    my_stock = read_my_stock(items)
    xml = build(items, stock, my_stock)
    ET.fromstring(xml.encode("utf-8"))  # проверка валидности до записи
    tmp = OUTPUT_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(xml)
    os.replace(tmp, OUTPUT_FILE)
    in_stock = sum(1 for c in items if stock.get(c, 0) > 0 or my_stock.get(c, 0) > 0)
    mine = sum(1 for c in items if my_stock.get(c, 0) > 0)
    missing = [c for c in items if c not in stock]
    print(f"Товаров: {len(items)}, в наличии: {in_stock} (на {MY_STORE}: {mine})")
    if missing:
        print("Нет в фиде Asbis:", ", ".join(missing))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("ОШИБКА:", e, file=sys.stderr)
        sys.exit(1)
