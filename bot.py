# -*- coding: utf-8 -*-
"""
Бот «Дешёвые билеты».
Следит за ценами на авиабилеты (данные Aviasales через Travelpayouts)
и присылает уведомление, когда цена опускается ниже заданной суммы.

Не требует установки библиотек: нужен только Python 3.9 или новее.
Настройки (токены) лежат в файле settings.txt рядом с этим файлом.
"""
import html
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

# На Mac Python иногда не доверяет сертификатам (антивирус/VPN, нет сертификатов).
# Если установлен пакет truststore, используем сертификаты системы.
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(BASE_DIR, "settings.txt")
# На сервере (Railway) данные лежат в постоянной папке DATA_DIR, иначе — рядом с bot.py
DATA_DIR = os.environ.get("DATA_DIR") or BASE_DIR
os.makedirs(DATA_DIR, exist_ok=True)
DB_FILE = os.path.join(DATA_DIR, "bot.db")
LOG_FILE = os.path.join(DATA_DIR, "bot.log")

log = logging.getLogger("bot")

# ---------------------------------------------------------------- настройки

CFG = {
    "BOT_TOKEN": "",
    "TP_TOKEN": "",
    "TP_MARKER": "",
    "ALLOWED_USERS": "",
    "CHECK_EVERY_MINUTES": "30",
}


def load_settings():
    # 1) файл settings.txt (на компьютере), 2) переменные окружения (на сервере) — важнее файла
    if os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                CFG[key.strip()] = value.strip()
    for key in list(CFG):
        if os.environ.get(key):
            CFG[key] = os.environ[key].strip()
    problems = []
    if not CFG["BOT_TOKEN"] or ":" not in CFG["BOT_TOKEN"]:
        problems.append("BOT_TOKEN (токен от @BotFather)")
    if not CFG["TP_TOKEN"]:
        problems.append("TP_TOKEN (API-токен Travelpayouts)")
    if problems:
        print("Не заданы настройки (settings.txt или переменные сервера): " + ", ".join(problems))
        sys.exit(1)


def check_minutes():
    """Как часто проверять цены, в минутах (не реже, чем раз в 10 минут)."""
    try:
        return max(10, int(float(CFG.get("CHECK_EVERY_MINUTES", "30").replace(",", "."))))
    except ValueError:
        return 30


def allowed_users():
    raw = CFG.get("ALLOWED_USERS", "").replace(" ", "")
    return {int(x) for x in raw.split(",") if x.lstrip("-").isdigit()}


def is_allowed(chat_id):
    users = allowed_users()
    return not users or chat_id in users


# ---------------------------------------------------------------- тексты и даты

ORIGINS = [("AYT", "Анталья"), ("GZP", "Газипаша (Аланья)")]

MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль",
          "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
              "августа", "сентября", "октября", "ноября", "декабря"]

BTN_ADD = "➕ Новая подписка"
BTN_LIST = "📋 Мои подписки"
BTN_CHECK = "🔎 Проверить сейчас"
BTN_REPORT = "📊 Отчёты"
BTN_ROUTE = "🧭 Построить маршрут"
BTN_CANCEL = "❌ Отмена"

MAIN_MENU = {
    "keyboard": [[{"text": BTN_ADD}], [{"text": BTN_ROUTE}], [{"text": BTN_LIST}, {"text": BTN_CHECK}], [{"text": BTN_REPORT}]],
    "resize_keyboard": True,
}

MAX_SUBS_PER_USER = 20


def esc(text):
    return html.escape(str(text), quote=False)


def current_ym():
    t = date.today()
    return f"{t.year:04d}-{t.month:02d}"


def months_from(start_ym=None, count=12):
    if start_ym:
        y, m = map(int, start_ym.split("-"))
    else:
        t = date.today()
        y, m = t.year, t.month
    result = []
    for _ in range(count):
        result.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return result


def when_label(value):
    """'2026-12' -> 'Декабрь 2026 (весь месяц)', '2026-12-14' -> '14 декабря 2026'"""
    if value and len(value) == 10:
        y, m, d = value.split("-")
        return f"{int(d)} {MONTHS_GEN[int(m) - 1]} {y}"
    return f"{month_label(value)} (весь месяц)"


def flex_label(flex):
    return f" ± {flex} {plural(flex, 'день', 'дня', 'дней')}" if flex else ""


def is_past(value, flex=0):
    if len(value) == 10:
        last = date.fromisoformat(value) + timedelta(days=flex)
        return last < date.today()
    return value < current_ym()


def days_keyboard(ym, prefix, min_day=1, chat_id=None):
    """Календарь кнопками: 'Весь месяц' + дни месяца (прошедшие дни не показываем)."""
    import calendar
    y, m = map(int, ym.split("-"))
    first = min_day
    today = date.today()
    if (y, m) == (today.year, today.month):
        first = max(first, today.day)
    days = list(range(first, calendar.monthrange(y, m)[1] + 1))
    rows = [[("📅 Весь месяц — самый дешёвый день", f"{prefix}:ALL")]]
    for i in range(0, len(days), 7):
        rows.append([(str(d), f"{prefix}:{y:04d}-{m:02d}-{d:02d}") for d in days[i:i + 7]])
    return with_back(chat_id, rows) if chat_id is not None else inline(rows)


def month_label(ym):
    y, m = ym.split("-")
    return f"{MONTHS[int(m) - 1].capitalize()} {y}"


def day_label(iso):
    """'2026-12-14T08:30:00+03:00' -> '14 декабря, 08:30'"""
    if not iso or len(iso) < 10:
        return "дата уточняется"
    y, m, d = iso[:10].split("-")
    text = f"{int(d)} {MONTHS_GEN[int(m) - 1]}"
    if len(iso) >= 16 and iso[10] == "T":
        text += f", {iso[11:16]}"
    return text


def plural(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def transfers_label(n):
    if n is None:
        return "пересадки: нет данных"
    if n == 0:
        return "прямой рейс"
    return f"{n} {plural(n, 'пересадка', 'пересадки', 'пересадок')}"


# ---------------------------------------------------------------- HTTP

def http_get_json(url, params=None):
    if params:
        url = url + "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={"User-Agent": "cheap-tickets-bot/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tg(method, **params):
    """Вызов Telegram Bot API. Возвращает result или None при ошибке."""
    url = f"https://api.telegram.org/bot{CFG['BOT_TOKEN']}/{method}"
    data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    timeout = params.get("timeout", 0) + 15
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return body.get("result")
    except urllib.error.HTTPError as e:
        log.warning("Telegram %s: %s %s", method, e.code, e.read()[:300])
    except Exception as e:  # сеть пропала и т.п.
        log.warning("Telegram %s: %s", method, e)
    return None


def send(chat_id, text, keyboard=None):
    params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": True}
    if keyboard is not None:
        params["reply_markup"] = keyboard
    return tg("sendMessage", **params)


def inline(rows):
    """rows: [[(текст, callback_data), ...], ...]; если данные начинаются с http — это ссылка."""
    keyboard = []
    for row in rows:
        buttons = []
        for text, value in row:
            if value.startswith("http"):
                buttons.append({"text": text, "url": value})
            else:
                buttons.append({"text": text, "callback_data": value})
        keyboard.append(buttons)
    return {"inline_keyboard": keyboard}


# ---------------------------------------------------------------- Travelpayouts

_AIRLINES = {}
_CITIES = {}   # код -> {"name", "lat", "lon", "fly"}


def load_cities():
    """Справочник городов Travelpayouts (координаты и русские названия). Грузится один раз."""
    if _CITIES:
        return _CITIES
    try:
        for c in http_get_json("https://api.travelpayouts.com/data/ru/cities.json"):
            coords = c.get("coordinates") or {}
            code = c.get("code")
            if not code:
                continue
            _CITIES[code] = {
                "name": c.get("name") or (c.get("name_translations") or {}).get("en") or code,
                "lat": coords.get("lat") or 0,
                "lon": coords.get("lon") or 0,
                "fly": c.get("has_flightable_airport", True),
            }
    except Exception as e:
        log.warning("Не удалось загрузить список городов: %s", e)
    return _CITIES


def city_name(code):
    return load_cities().get(code, {}).get("name", code)


def distance_km(a, b):
    import math
    lat1, lon1, lat2, lon2 = map(math.radians, (a["lat"], a["lon"], b["lat"], b["lon"]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def nearby_cities(codes, radius_km):
    """Города с аэропортами в радиусе radius_km от любого из выбранных. [(код, название, км)]"""
    cities = load_cities()
    centers = [cities[c] for c in codes if c in cities and (cities[c]["lat"] or cities[c]["lon"])]
    found = {}
    for code, info in cities.items():
        if code in codes or not info["fly"] or not (info["lat"] or info["lon"]):
            continue
        dist = min((distance_km(center, info) for center in centers), default=None)
        if dist is not None and dist <= radius_km:
            found[code] = (code, info["name"], int(dist))
    return sorted(found.values(), key=lambda x: x[2])


def airline_name(code):
    if not code:
        return ""
    if not _AIRLINES:
        try:
            for a in http_get_json("https://api.travelpayouts.com/data/ru/airlines.json"):
                name = a.get("name") or (a.get("name_translations") or {}).get("en")
                if a.get("code") and name:
                    _AIRLINES[a["code"]] = name
        except Exception as e:
            log.warning("Не удалось загрузить список авиакомпаний: %s", e)
    return _AIRLINES.get(code, code)


def find_places(term):
    """Ищет город по названию. Возвращает [(код, 'Город, Страна'), ...]."""
    try:
        items = http_get_json("https://autocomplete.travelpayouts.com/places2",
                              {"term": term, "locale": "ru", "types[]": ["city", "airport"]})
    except Exception as e:
        log.warning("Поиск города '%s': %s", term, e)
        return None
    result, seen = [], set()
    for it in items:
        code = it.get("code")
        if not code or code in seen:
            continue
        seen.add(code)
        name = it.get("name") or code
        if it.get("type") == "airport" and it.get("city_name"):
            name = f"{it['city_name']}, аэропорт {name}"
        if it.get("country_name"):
            name += f", {it['country_name']}"
        result.append((code, name))
        if len(result) >= 6:
            break
    return result


class PriceError(Exception):
    pass


def sub_flex(sub):
    try:
        return int(sub["flex"] or 0)
    except (IndexError, KeyError, TypeError):
        return 0


def date_window(value, flex):
    """Для конкретной даты с гибкостью: (первый день, последний день). Иначе None."""
    if not value or len(value) != 10 or not flex:
        return None
    d = date.fromisoformat(value)
    return d - timedelta(days=flex), d + timedelta(days=flex)


def query_values(value, window):
    """Что передать в API: саму дату/месяц или месяцы, которые покрывает окно."""
    if not window:
        return [value]
    a, b = window
    return sorted({f"{a.year:04d}-{a.month:02d}", f"{b.year:04d}-{b.month:02d}"})


def in_window(iso, window):
    if not window:
        return True
    return bool(iso) and window[0].isoformat() <= iso[:10] <= window[1].isoformat()


def _fetch(origin, dest, sub, dep_value, ret_value, filtering):
    params = {
        "origin": origin,
        "departure_at": dep_value,
        "one_way": "false" if ret_value else "true",
        "direct": "true" if sub["direct"] else "false",
        "sorting": "price",
        "unique": "false" if dest else "true",
        "limit": 1000 if filtering else 30,
        "currency": sub_cur(sub),
        "token": CFG["TP_TOKEN"],
    }
    if dest:
        params["destination"] = dest
    if ret_value:
        params["return_at"] = ret_value
    try:
        resp = http_get_json("https://api.travelpayouts.com/aviasales/v3/prices_for_dates", params)
    except Exception as e:
        raise PriceError(str(e))
    if not resp.get("success", False):
        raise PriceError(str(resp.get("error") or resp)[:300])
    return [t for t in (resp.get("data") or []) if isinstance(t.get("price"), (int, float))]


def _cheapest_route(origin, dest, sub):
    flex = sub_flex(sub)
    dep_win = date_window(sub["month"], flex)
    ret_win = date_window(sub["return_month"], flex) if sub["return_month"] else None
    # direct=0 значит «можно с 1 пересадкой»: берём больше билетов и отсекаем 2+ пересадки
    filtering = bool(dep_win or ret_win) or not sub["direct"]
    tickets = []
    api_dest = None if dest == ANYWHERE else dest
    if api_dest is None:
        filtering = True
    for dep in query_values(sub["month"], dep_win):
        for ret in (query_values(sub["return_month"], ret_win) if sub["return_month"] else [None]):
            tickets += _fetch(origin, api_dest, sub, dep, ret, filtering)
    tickets = [t for t in tickets
               if in_window(t.get("departure_at"), dep_win) and in_window(t.get("return_at"), ret_win)]
    if not sub["direct"]:
        tickets = [t for t in tickets
                   if (t.get("transfers") or 0) <= 1 and (t.get("return_transfers") or 0) <= 1]
    if not tickets:
        return None
    if dest == ANYWHERE:
        # «куда угодно»: лучший билет по каждому городу назначения
        best_by_dest = {}
        for t in tickets:
            d = t.get("destination")
            if d and d != origin and (d not in best_by_dest or t["price"] < best_by_dest[d]["price"]):
                best_by_dest[d] = t
        result = []
        for d, t in best_by_dest.items():
            t = dict(t)
            t["_origin"], t["_dest"] = origin, d
            result.append(t)
        return result
    best = dict(min(tickets, key=lambda t: t["price"]))
    best["_origin"], best["_dest"] = origin, dest
    return best


def route_offers(sub):
    """Лучший билет по каждому направлению (откуда × куда), от дешёвого к дорогому."""
    pairs = [(o, d) for o in sub["origin"].split(",") for d in sub["dest"].split(",") if o and d and o != d]
    found, errors = [], []
    for origin, dest in pairs:
        try:
            t = _cheapest_route(origin, dest, sub)
            if isinstance(t, list):
                found.extend(t)
            elif t:
                found.append(t)
        except PriceError as e:
            errors.append(str(e))
        if len(pairs) > 1:
            time.sleep(0.3)
    if errors and len(errors) == len(pairs):
        raise PriceError("; ".join(errors[:3]))
    if sub["dest"] == ANYWHERE:
        best = {}
        for t in found:
            if t["_dest"] not in best or t["price"] < best[t["_dest"]]["price"]:
                best[t["_dest"]] = t
        found = list(best.values())
    return sorted(found, key=lambda t: t["price"])


ANYWHERE = "ANY"


def city_names(sub, field):
    codes = sub[field].split(",")
    names = sub[field + "_name"].split(" / ")
    if len(names) != len(codes):
        names = [dict(ORIGINS).get(c, c) for c in codes]
    return dict(zip(codes, names))


def ticket_route(sub, t, bold=True):
    o = city_names(sub, "origin").get(t["_origin"], t["_origin"])
    d = city_names(sub, "dest").get(t["_dest"]) or city_name(t["_dest"])
    text = f"{esc(o)} {'⇄' if sub['return_month'] else '→'} {esc(d)}"
    return f"<b>{text}</b>" if bold else text


def offers_block(sub, offers, title="📊 Другие направления:"):
    if not offers:
        return ""
    lines = ["", "", title]
    for t in offers[:12 if sub["dest"] == ANYWHERE else 8]:
        url = html.escape(buy_link(t, sub_pax(sub)), quote=True)
        when = day_label((t.get("departure_at") or "")[:10])
        if t.get("transfers"):
            when += f", {transfers_label(t.get('transfers'))}"
        lines.append(f"• {ticket_route(sub, t, bold=False)} — <a href=\"{url}\">{money3(t['price'], sub_cur(sub))}</a>, {when}")
    return "\n".join(lines)


def sub_pax(sub):
    try:
        return max(1, int(sub["passengers"] or 1))
    except (IndexError, KeyError, TypeError, ValueError):
        return 1


CURRENCIES = {"usd": ("$ Доллары", "в долларах", 150),
              "try": ("₺ Лиры", "в лирах", 6000),
              "rub": ("₽ Рубли", "в рублях", 12000)}


def sub_cur(sub):
    try:
        cur = (sub["currency"] or "usd").lower()
    except (IndexError, KeyError, TypeError):
        cur = "usd"
    return cur if cur in CURRENCIES else "usd"


def money(amount, cur):
    n = f"{int(round(amount)):,}".replace(",", " ")
    if cur == "usd":
        return f"${n}"
    return f"{n} {'₺' if cur == 'try' else '₽'}"


_RATES = {"t": 0, "rates": {}}   # курсы к доллару, обновляются раз в 6 часов


def usd_rates():
    """{'usd': 1, 'try': 34.1, 'rub': 92.5} — курсы за 1 доллар. Пусто, если не удалось загрузить."""
    if time.time() - _RATES["t"] < 6 * 3600 and _RATES["rates"]:
        return _RATES["rates"]
    try:
        data = http_get_json("https://open.er-api.com/v6/latest/USD")
        r = data.get("rates") or {}
        if r.get("TRY") and r.get("RUB"):
            _RATES["rates"] = {"usd": 1.0, "try": float(r["TRY"]), "rub": float(r["RUB"])}
            _RATES["t"] = time.time()
    except Exception as e:
        log.warning("Не удалось обновить курсы валют: %s", e)
    return _RATES["rates"]


def convert(amount, cur_from, cur_to):
    rates = usd_rates()
    if cur_from == cur_to:
        return amount
    if not rates:
        return None
    return amount / rates[cur_from] * rates[cur_to]


def money3(amount, cur):
    """«6 999 ₽ · ≈ $76 · ≈ 2 620 ₺» — сначала в валюте подписки, потом примерно в остальных."""
    parts = [money(amount, cur)]
    for other in ("rub", "usd", "try"):
        if other == cur:
            continue
        value = convert(amount, cur, other)
        if value is not None:
            parts.append("≈ " + money(value, other))
    return " · ".join(parts)


def parse_limit(text):
    """'100$' / '3 500 лир' / '8000₽' → (число, валюта). Без значка — доллары."""
    t = text.lower().replace(",", ".")
    digits = "".join(ch for ch in t if ch.isdigit() or ch == ".")
    try:
        value = int(float(digits))
    except ValueError:
        return None, None
    if any(x in t for x in ("₺", "лир", "try", "tl")):
        cur = "try"
    elif any(x in t for x in ("₽", "руб", "rub", "р.", " р")) or t.rstrip().endswith("р"):
        cur = "rub"
    else:
        cur = "usd"
    return value, cur


def pax_label(n):
    return f"{n} {plural(n, 'пассажир', 'пассажира', 'пассажиров')}"


def compare_links(sub, ticket):
    """Ссылки на тот же поиск на других сайтах (цены там бот не знает — только открывает поиск)."""
    o, d = ticket.get("_origin", ""), ticket.get("_dest", "")
    dep = (ticket.get("departure_at") or "")[:10]
    ret = (ticket.get("return_at") or "")[:10] if sub["return_month"] else ""
    if not (o and d and len(dep) == 10):
        return []
    pax, cur = sub_pax(sub), sub_cur(sub).upper()
    q = urllib.parse.quote
    links = []
    # Trip.com
    trip = (f"https://www.trip.com/flights/showfarefirst?dcity={o.lower()}&acity={d.lower()}&ddate={dep}"
            f"&triptype={'rt' if ret else 'ow'}&class=y&quantity={pax}&locale=ru-RU&curr={cur}")
    if ret:
        trip += f"&rdate={ret}"
    links.append(("Trip.com", trip))
    # Яндекс: поиск Яндекса показывает блок цен Яндекс Путешествий
    names_o = (city_names(sub, "origin").get(o) or city_name(o)).split(" (")[0]
    names_d = (city_names(sub, "dest").get(d) or city_name(d)).split(" (")[0]
    when = day_label(dep)
    text = f"авиабилеты {names_o} {names_d} {when}" + (f" обратно {day_label(ret)}" if ret else "")
    links.append(("Яндекс Путешествия", "https://yandex.ru/search/?text=" + q(text)))
    # Skyscanner
    yymmdd = lambda iso: iso[2:4] + iso[5:7] + iso[8:10]
    sky = f"https://www.skyscanner.net/transport/flights/{o.lower()}/{d.lower()}/{yymmdd(dep)}/"
    if ret:
        sky += f"{yymmdd(ret)}/"
    sky += f"?adultsv2={pax}&cabinclass=economy&rtn={1 if ret else 0}"
    if sub["direct"]:
        sky += "&preferdirects=true"
    links.append(("Skyscanner", sky))
    # Google Flights
    gq = f"Flights from {o} to {d} on {dep}" + (f" through {ret}" if ret else " one way")
    gq += f" for {pax} adult{'s' if pax > 1 else ''}" + (" nonstop" if sub["direct"] else "")
    links.append(("Google Flights", "https://www.google.com/travel/flights?q=" + q(gq) + f"&curr={cur}"))
    return links


def ticket_keyboard(sub, ticket):
    rows = [[("🛒 Купить на Aviasales", buy_link(ticket, sub_pax(sub)))]]
    other = [(f"🔎 {name}", url) for name, url in compare_links(sub, ticket)]
    rows += [other[i:i + 2] for i in range(0, len(other), 2)]
    return inline(rows)


def buy_link(ticket, pax=1):
    link = ticket.get("link") or ""
    if not link.startswith("/"):
        return "https://www.aviasales.ru/"
    if pax > 1:
        # /search/AYT1412MOW1?... — последняя цифра перед «?» — число пассажиров
        link = re.sub(r"^(/search/[A-Z]{3}\d{4}[A-Z]{3}(?:\d{4})?)1(?=\?|$)", rf"\g<1>{pax}", link)
    url = "https://www.aviasales.ru" + link
    if CFG.get("TP_MARKER"):
        url += ("&" if "?" in url else "?") + "marker=" + urllib.parse.quote(CFG["TP_MARKER"])
    return url


# ---------------------------------------------------------------- база данных

def db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                origin TEXT NOT NULL, origin_name TEXT NOT NULL,
                dest TEXT NOT NULL, dest_name TEXT NOT NULL,
                month TEXT NOT NULL,
                return_month TEXT,
                direct INTEGER NOT NULL DEFAULT 0,
                max_price INTEGER NOT NULL,
                last_price INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )""")
        cols = [r[1] for r in conn.execute("PRAGMA table_info(subs)")]
        if "flex" not in cols:
            conn.execute("ALTER TABLE subs ADD COLUMN flex INTEGER NOT NULL DEFAULT 0")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_settings (
                chat_id INTEGER PRIMARY KEY,
                report TEXT NOT NULL DEFAULT 'daily',
                last_daily TEXT
            )""")
        if "passengers" not in cols:
            conn.execute("ALTER TABLE subs ADD COLUMN passengers INTEGER NOT NULL DEFAULT 1")
        if "currency" not in cols:
            conn.execute("ALTER TABLE subs ADD COLUMN currency TEXT NOT NULL DEFAULT 'usd'")


def route_label(sub):
    arrow = "⇄" if sub["return_month"] else "→"
    text = f"<b>{esc(sub['origin_name'])} {arrow} {esc(sub['dest_name'])}</b>"
    fl = flex_label(sub_flex(sub)) if len(sub["month"]) == 10 else ""
    when = when_label(sub["month"]) + fl
    if sub["return_month"]:
        rfl = flex_label(sub_flex(sub)) if len(sub["return_month"]) == 10 else ""
        when += f"\n📅 Обратно: {when_label(sub['return_month'])}{rfl}"
    text += f"\n📅 {when}"
    text += "\n🔁 только прямые" if sub["direct"] else "\n🔁 прямые или с 1 пересадкой"
    pax = sub_pax(sub)
    text += f"\n👥 {pax_label(pax)}"
    text += f"\n💵 лимит: {money3(sub['max_price'], sub_cur(sub))}" + (" за человека" if pax > 1 else "")
    return text


# ---------------------------------------------------------------- проверка цен

def process_sub(conn, sub, verbose=False):
    """Проверяет одну подписку. Шлёт уведомление, если цена ниже лимита.
    verbose=True — ещё и сообщает текущую цену, даже если она выше лимита."""
    chat_id = sub["chat_id"]
    short = short_label(sub)
    cur = sub_cur(sub)

    if is_past(sub["month"], sub_flex(sub)):
        conn.execute("DELETE FROM subs WHERE id = ?", (sub["id"],))
        send(chat_id, "🗂 Подписка завершена: дата вылета уже прошла.\n\n" + route_label(sub))
        return None

    try:
        offers = route_offers(sub)
    except PriceError as e:
        log.warning("Ошибка цены для подписки %s: %s", sub["id"], e)
        if verbose:
            send(chat_id, "⚠️ Не получилось проверить цены, попробую позже.\n\n" + route_label(sub))
        return f"⚠️ {short} — не удалось проверить, попробую позже"

    if not offers:
        if verbose:
            send(chat_id, route_label(sub) + "\n\n🤷 Пока билетов в базе нет. Слежу дальше 👀")
        return f"🤷 {short} — билетов в базе пока нет"
    ticket = offers[0]

    price = int(round(ticket["price"]))
    last = sub["last_price"]
    multi = "," in sub["origin"] or "," in sub["dest"]
    where = f" ({ticket_route(sub, ticket, bold=False)})" if multi else ""

    if price <= sub["max_price"]:
        if last is None or price < last:
            conn.execute("UPDATE subs SET last_price = ? WHERE id = ?", (price, sub["id"]))
            notify(sub, offers, price, dropped_again=last is not None)
        elif verbose:
            send(chat_id, route_label(sub) + f"\n\n✅ Дешевле всего: {ticket_route(sub, ticket)} — "
                 f"от <b>{money3(price, sub_cur(sub))}</b>. Это ниже лимита, я уже присылала этот билет."
                 + offers_block(sub, offers[1:]),
                 ticket_keyboard(sub, ticket))
    else:
        if last is not None:
            # цена снова поднялась выше лимита — если опустится, сообщим заново
            conn.execute("UPDATE subs SET last_price = NULL WHERE id = ?", (sub["id"],))
        if verbose:
            send(chat_id, route_label(sub) + "\n\n📈 Пока дороже лимита. Слежу дальше 👀"
                 + offers_block(sub, offers, "💵 Цены сейчас:"))
        return f"📈 {short} — сейчас от {money3(price, cur)}{where}, лимит {money(sub['max_price'], cur)}"
    return f"✅ {short} — от {money3(price, cur)}{where}, ниже лимита {money(sub['max_price'], cur)}"


def short_label(sub):
    arrow = "⇄" if sub["return_month"] else "→"
    fl = flex_label(sub_flex(sub)) if len(sub["month"]) == 10 else ""
    when = when_label(sub["month"]).replace(" (весь месяц)", "") + fl
    return f"<b>{esc(sub['origin_name'])} {arrow} {esc(sub['dest_name'])}</b>, {when}"


def notify(sub, offers, price, dropped_again=False):
    ticket = offers[0]
    title = "📉 Цена упала ещё ниже!" if dropped_again else "🔥 Нашёлся билет дешевле вашего лимита!"
    lines = [title, "",
             f"✈️ {ticket_route(sub, ticket)}",
             f"📅 Вылет: {day_label(ticket.get('departure_at'))}"]
    if sub["return_month"] and ticket.get("return_at"):
        lines.append(f"📅 Обратно: {day_label(ticket.get('return_at'))}")
    lines.append(f"🔁 {transfers_label(ticket.get('transfers'))}")
    airline = airline_name(ticket.get("airline"))
    if airline:
        lines.append(f"🛫 {esc(airline)}")
    pax = sub_pax(sub)
    cur = sub_cur(sub)
    if pax > 1:
        lines.append(f"💵 <b>от {money3(price, cur)}</b> за человека")
        lines.append(f"👥 за {pax_label(pax)}: <b>{money3(price * pax, cur)}</b>")
        lines.append(f"🎯 ваш лимит: {money(sub['max_price'], cur)} за человека")
    else:
        lines.append(f"💵 <b>от {money3(price, cur)}</b>")
        lines.append(f"🎯 ваш лимит: {money(sub['max_price'], cur)}")
    text = "\n".join(lines) + offers_block(sub, offers[1:])
    text += "\n\n<i>Цены из базы Aviasales, при покупке могут немного отличаться.</i>"
    text += "\n\n🔎 Сравните цену на других сайтах — кнопки ниже откроют тот же рейс и дату."
    send(sub["chat_id"], text, ticket_keyboard(sub, ticket))


REPORT_MODES = {
    "each": "после каждой проверки (каждые 30 мин)",
    "daily": "раз в день, в 10:00",
    "off": "только когда нашёлся билет дешевле лимита",
}


def local_now():
    """Время пользователя (Турция, UTC+3), можно поменять переменной TZ_OFFSET."""
    try:
        offset = float(CFG.get("TZ_OFFSET") or os.environ.get("TZ_OFFSET") or 3)
    except ValueError:
        offset = 3
    return time.gmtime(time.time() + offset * 3600)


def get_report_mode(conn, chat_id):
    row = conn.execute("SELECT report FROM user_settings WHERE chat_id = ?", (chat_id,)).fetchone()
    return row["report"] if row and row["report"] in REPORT_MODES else "daily"


def set_report_mode(chat_id, mode):
    with db() as conn:
        conn.execute("INSERT INTO user_settings (chat_id, report) VALUES (?, ?) "
                     "ON CONFLICT(chat_id) DO UPDATE SET report = excluded.report", (chat_id, mode))


def send_report(conn, chat_id, lines, title):
    now = local_now()
    text = f"{title} ({time.strftime('%d.%m %H:%M', now)})\n\n" + "\n".join(f"• {l}" for l in lines)
    text += "\n\n<i>Как только билет станет дешевле лимита — пришлю отдельное уведомление.</i>"
    send(chat_id, text)


def run_all_checks():
    log.info("Плановая проверка цен…")
    reports = {}
    with db() as conn:
        subs = conn.execute("SELECT * FROM subs ORDER BY id").fetchall()
        for sub in subs:
            try:
                line = process_sub(conn, sub)
                if line:
                    reports.setdefault(sub["chat_id"], []).append(line)
            except Exception:
                log.exception("Сбой при проверке подписки %s", sub["id"])
            conn.commit()
            time.sleep(0.5)

        now = local_now()
        today = time.strftime("%Y-%m-%d", now)
        try:
            report_hour = int(CFG.get("REPORT_HOUR") or 10)
        except ValueError:
            report_hour = 10
        for chat_id, lines in reports.items():
            mode = get_report_mode(conn, chat_id)
            try:
                if mode == "each":
                    send_report(conn, chat_id, lines, "📊 Отчёт о проверке цен")
                elif mode == "daily" and now.tm_hour >= report_hour:
                    row = conn.execute("SELECT last_daily FROM user_settings WHERE chat_id = ?",
                                       (chat_id,)).fetchone()
                    if not row or row["last_daily"] != today:
                        send_report(conn, chat_id, lines, "📊 Ежедневный отчёт")
                        conn.execute("INSERT INTO user_settings (chat_id, report, last_daily) VALUES (?, 'daily', ?) "
                                     "ON CONFLICT(chat_id) DO UPDATE SET last_daily = excluded.last_daily",
                                     (chat_id, today))
                        conn.commit()
            except Exception:
                log.exception("Сбой при отправке отчёта %s", chat_id)
    log.info("Проверено подписок: %s", len(subs))


# ---------------------------------------------------------------- маршруты с пересадками

# Крупные города, через которые часто выходит дешевле (бот проверяет пересадку в каждом)
HUBS = ["IST", "MOW", "LED", "KZN", "SVX", "OVB", "KJA", "IKT", "KHV", "AER", "KRR", "MRV",
        "UFA", "KUF", "ALA", "NQZ", "TAS", "FRU", "EVN", "TBS", "BAK", "DXB", "SEL", "BJS", "SHA"]
ROUTE_CUR = "rub"
MIN_CONNECT_H = 4          # минимум на пересадку между отдельными билетами
MIN_CONNECT_OTHER_AP_H = 6 # если прилёт и вылет из разных аэропортов города
MAX_CONNECT_H = 36         # максимум (с ночёвкой)
ROUTE_BUSY = set()


def _dt(iso):
    try:
        d = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else None  # без часового пояса время сравнивать нельзя


def _arrival(t):
    dep = _dt(t.get("departure_at"))
    minutes = t.get("duration_to") or t.get("duration")
    if not dep or not minutes:
        return None
    return dep + timedelta(minutes=int(minutes))


def _hm(hours_float):
    m = int(round(hours_float * 60))
    d, m = divmod(m, 24 * 60)
    h, m = divmod(m, 60)
    parts = []
    if d:
        parts.append(f"{d} д")
    if h:
        parts.append(f"{h} ч")
    if m and not d:
        parts.append(f"{m} мин")
    return " ".join(parts) or "0 мин"


def _route_fetch(origin, dest, values, window):
    fake_sub = {"direct": 0, "currency": ROUTE_CUR}
    found = []
    for v in values:
        try:
            found += _fetch(origin, dest, fake_sub, v, None, True)
        except PriceError as e:
            log.info("Маршрут %s→%s: %s", origin, dest, e)
        time.sleep(0.25)
    found = [t for t in found if (t.get("transfers") or 0) <= 1]
    if window:
        found = [t for t in found if in_window(t.get("departure_at"), window)]
    for t in found:
        t["_origin"], t["_dest"] = origin, dest
    return found


def route_window(value, flex):
    """Окно дат вылета: (первый, последний день)."""
    import calendar
    if len(value) == 10:
        d = date.fromisoformat(value)
        a, b = d - timedelta(days=flex), d + timedelta(days=flex)
    else:
        y, m = map(int, value.split("-"))
        a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
    return max(a, date.today()), b


def _months_between(a, b):
    out, d = [], date(a.year, a.month, 1)
    while d <= b:
        out.append(f"{d.year:04d}-{d.month:02d}")
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return out


def find_routes(origins, dest, value, flex, progress=None):
    """Самые дешёвые варианты: один билет или два отдельных через пересадочный город."""
    win1 = route_window(value, flex)
    win2 = (win1[0], win1[1] + timedelta(days=2))
    m1, m2 = _months_between(*win1), _months_between(*win2)
    routes = []

    # 1) готовый билет (пересадки внутри одного билета, до 1)
    for o in origins:
        for t in _route_fetch(o, dest, m1, win1):
            routes.append({"total": t["price"], "legs": [t]})

    # 2) два отдельных билета через пересадочный город
    hubs = [h for h in HUBS if h not in origins and h != dest]
    second = {}
    for i, h in enumerate(hubs):
        legs = _route_fetch(h, dest, m2, win2)
        if legs:
            second[h] = legs
        if progress and i == len(hubs) // 2:
            progress()
    for h, legs2 in second.items():
        for o in origins:
            for t1 in _route_fetch(o, h, m1, win1):
                arr = _arrival(t1)
                best = None
                for t2 in legs2:
                    dep2 = _dt(t2.get("departure_at"))
                    if arr and dep2:
                        other_ap = (t1.get("destination_airport") and t2.get("origin_airport")
                                    and t1["destination_airport"] != t2["origin_airport"])
                        gap = (dep2 - arr).total_seconds() / 3600
                        need = MIN_CONNECT_OTHER_AP_H if other_ap else MIN_CONNECT_H
                        if not need <= gap <= MAX_CONNECT_H:
                            continue
                    elif not (t2.get("departure_at", "")[:10] > t1.get("departure_at", "")[:10]):
                        continue  # нет времени прилёта — берём только вылет на следующий день и позже
                    if best is None or t2["price"] < best["price"]:
                        best = t2
                if best:
                    routes.append({"total": t1["price"] + best["price"], "legs": [t1, best], "hub": h})

    # лучший вариант на каждый способ (прямой билет / через каждый город), от дешёвого
    best_by_kind = {}
    for r in routes:
        key = r.get("hub") or "one"
        if key not in best_by_kind or r["total"] < best_by_kind[key]["total"]:
            best_by_kind[key] = r
    return sorted(best_by_kind.values(), key=lambda r: r["total"])


def _leg_line(t):
    a = city_name(t["_origin"])
    b = city_name(t["_dest"])
    url = html.escape(buy_link(t), quote=True)
    air = airline_name(t.get("airline"))
    extra = f" · {esc(air)}" if air else ""
    return (f"✈️ {esc(a)} → {esc(b)} — {day_label(t.get('departure_at'))}\n"
            f"     {money(t['price'], ROUTE_CUR)} · {transfers_label(t.get('transfers'))}{extra} · "
            f"<a href=\"{url}\">купить</a>")


def route_text(i, r):
    legs = r["legs"]
    lines = [f"<b>{i}) {money3(r['total'], ROUTE_CUR)}</b>"]
    if len(legs) == 1:
        lines.append("🎫 Один билет — пересадку делает авиакомпания")
    else:
        lines.append(f"🔀 Пересадка: {esc(city_name(r['hub']))} — два отдельных билета")
    lines.append(_leg_line(legs[0]))
    if len(legs) == 2:
        t1, t2 = legs
        arr, dep2 = _arrival(t1), _dt(t2.get("departure_at"))
        wait = f"⏳ Пересадка {_hm((dep2 - arr).total_seconds() / 3600)}" if arr and dep2 else "⏳ Пересадка: время уточните"
        a1, a2 = t1.get("destination_airport"), t2.get("origin_airport")
        if a1 and a2 and a1 != a2:
            wait += f" · ⚠️ смена аэропорта: прилёт {a1}, вылет {a2}"
        lines.append(wait)
        lines.append(_leg_line(t2))
    start, end = _dt(legs[0].get("departure_at")), _arrival(legs[-1])
    if start and end:
        lines.append(f"🕐 Весь путь ≈ {_hm((end - start).total_seconds() / 3600)}")
    return "\n".join(lines)


def run_route_search(chat_id, origins, dest, value, flex):
    try:
        names = " / ".join(city_name(o) for o in origins)
        routes = find_routes(origins, dest, value, flex,
                             progress=lambda: send(chat_id, "⏳ Проверила половину пересадочных городов…"))
        title = (f"🧭 <b>{esc(names)} → {esc(city_name(dest))}</b>\n"
                 f"📅 {when_label(value)}{flex_label(flex)}\n")
        if not routes:
            send(chat_id, title + "\nНе нашла билетов на эти даты 😔 Попробуйте другой месяц или гибкие даты.", MAIN_MENU)
            return
        body = "\n\n".join(route_text(i + 1, r) for i, r in enumerate(routes[:5]))
        note = ("\n\n<i>Цены — за одного человека, по данным Aviasales, могут меняться. "
                "Если билеты отдельные, при задержке первого рейса на второй никто не пересадит, "
                "а багаж нужно получить и сдать заново — запас по времени уже заложен.</i>")
        send(chat_id, title + "\n" + body + note, MAIN_MENU)
    except Exception:
        log.exception("Поиск маршрута")
        send(chat_id, "⚠️ Что-то пошло не так при поиске. Попробуйте ещё раз через пару минут.", MAIN_MENU)
    finally:
        ROUTE_BUSY.discard(chat_id)


def start_route(chat_id):
    STATE[chat_id] = {"step": "rt_from", "mode": "route", "names": dict(ORIGINS)}
    send(chat_id, "Строим маршрут 🧭", {"keyboard": [[{"text": BTN_CANCEL}]], "resize_keyboard": True})
    rt_ask_from(chat_id)


def rt_ask_from(chat_id, _arg=None):
    push_step(chat_id, "rt_ask_from")
    STATE[chat_id]["step"] = "rt_from"
    rows = [[("Анталья + Газипаша", "rf:AYT,GZP")], [("Анталья", "rf:AYT"), ("Газипаша (Аланья)", "rf:GZP")]]
    send(chat_id, "Шаг 1 из 4. <b>Откуда?</b>\nНажмите кнопку или напишите другой город.", with_back(chat_id, rows))


def rt_ask_to(chat_id, _arg=None):
    push_step(chat_id, "rt_ask_to")
    STATE[chat_id]["step"] = "rt_to"
    send(chat_id, "Шаг 2 из 4. <b>Куда?</b>\nНапишите город, например <i>Владивосток</i>.", with_back(chat_id, []))


def rt_ask_month(chat_id, _arg=None):
    push_step(chat_id, "rt_ask_month")
    STATE[chat_id]["step"] = "rt_month"
    months = months_from()
    rows = [[(month_label(m), f"rm:{m}") for m in months[i:i + 3]] for i in range(0, 12, 3)]
    send(chat_id, "Шаг 3 из 4. <b>В каком месяце едем?</b>", with_back(chat_id, rows))


def rt_ask_day(chat_id, _arg=None):
    push_step(chat_id, "rt_ask_day")
    STATE[chat_id]["step"] = "rt_day"
    send(chat_id, "Шаг 4 из 4. <b>Какого числа вылет?</b>\n«Весь месяц» — найду самый дешёвый день.",
         days_keyboard(STATE[chat_id]["month"][:7], "rdy", chat_id=chat_id))


def rt_ask_flex(chat_id, _arg=None):
    push_step(chat_id, "rt_ask_flex")
    STATE[chat_id]["step"] = "rt_flex"
    send(chat_id, "<b>Насколько гибкая дата?</b>",
         with_back(chat_id, [[("Только эта дата", "rfx:0")], [("± 2 дня", "rfx:2"), ("± 3 дня", "rfx:3")],
                             [("± 5 дней", "rfx:5"), ("± 7 дней", "rfx:7")]]))


def rt_launch(chat_id):
    s = STATE.pop(chat_id)
    if chat_id in ROUTE_BUSY:
        send(chat_id, "Я ещё ищу предыдущий маршрут, подождите минутку 🙂", MAIN_MENU)
        return
    ROUTE_BUSY.add(chat_id)
    send(chat_id, "🔎 Ищу самые дешёвые пути: один билет и варианты с пересадкой в "
                  f"{len(HUBS)} крупных городах. Это займёт 1–2 минуты…")
    import threading
    threading.Thread(target=run_route_search, daemon=True,
                     args=(chat_id, s["origins"], s["dest"], s["month"], s.get("flex", 0))).start()


def route_callback(chat_id, kind, value, state):
    step = state["step"]
    if kind == "rf" and step == "rt_from":
        codes = [c for c in value.split(",") if c]
        state["origins"] = codes
        rt_ask_to(chat_id)
    elif kind == "rto" and step == "rt_to":
        if value in state.get("origins", []):
            send(chat_id, "Это тот же город, что и вылет 🙃 Выберите другой.")
            return
        state["dest"] = value
        state.pop("options", None)
        rt_ask_month(chat_id)
    elif kind == "rfo" and step == "rt_from":
        state["origins"] = [value]
        state.pop("options", None)
        rt_ask_to(chat_id)
    elif kind == "rm" and step == "rt_month":
        state["month"] = value
        rt_ask_day(chat_id)
    elif kind == "rdy" and step == "rt_day":
        if value == "ALL":
            state["flex"] = 0
            rt_launch(chat_id)
        else:
            state["month"] = value
            rt_ask_flex(chat_id)
    elif kind == "rfx" and step == "rt_flex":
        state["flex"] = int(value) if value in ("0", "2", "3", "5", "7") else 0
        rt_launch(chat_id)
    else:
        send(chat_id, "Эта кнопка уже не активна — ответьте на последний вопрос.")


# ---------------------------------------------------------------- диалог

STATE = {}  # chat_id -> {"step": ..., ...}


def start_add(chat_id):
    with db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM subs WHERE chat_id = ?", (chat_id,)).fetchone()[0]
    if count >= MAX_SUBS_PER_USER:
        send(chat_id, f"У вас уже {count} подписок — это максимум. Удалите ненужные в «{BTN_LIST}».")
        return
    STATE[chat_id] = {"step": "origin", "origins": [], "dests": [], "names": dict(ORIGINS)}
    send(chat_id, "Создаём подписку ✈️", {"keyboard": [[{"text": BTN_CANCEL}]], "resize_keyboard": True})
    show_picker(chat_id, "origins")


MAX_CITIES = 10
BACK_BTN = ("⬅️ Назад", "back:1")


def push_step(chat_id, name, arg=None):
    """Запоминает шаг, чтобы к нему можно было вернуться кнопкой «Назад»."""
    s = STATE[chat_id]
    hist = s.setdefault("hist", [])
    if s.pop("_back", False):
        return
    if not hist or hist[-1] != [name, arg]:
        hist.append([name, arg])


def with_back(chat_id, rows):
    rows = list(rows)
    if len(STATE.get(chat_id, {}).get("hist", [])) > 1:
        rows.append([BACK_BTN])
    return inline(rows)


def go_back(chat_id):
    s = STATE[chat_id]
    hist = s.get("hist", [])
    if len(hist) < 2:
        send(chat_id, "Это первый шаг — назад некуда 🙂")
        return
    hist.pop()
    name, arg = hist[-1]
    s["_back"] = True
    s.pop("options", None)
    STEP_FUNCS[name](chat_id, arg)


def picker(chat_id, which):
    s = STATE[chat_id]
    codes, names = s[which], s["names"]
    if which == "origins":
        text = ("Шаг 1 из 8. <b>Откуда летим?</b>\n"
                f"Можно выбрать несколько городов (до {MAX_CITIES}) — я найду, откуда дешевле.\n"
                "Нажмите на аэропорт или напишите название другого города.")
        rm, go = "or", "go:o"
        rows = [[(("✅ " if c in codes else "") + n, f"ot:{c}")] for c, n in ORIGINS]
        extra = [c for c in codes if c not in dict(ORIGINS)]
    else:
        text = ("Шаг 2 из 8. <b>Куда летим?</b>\n"
                f"Напишите город, например <i>Москва</i>. Можно добавить несколько (до {MAX_CITIES}).\n"
                "Или нажмите «🌍 Куда угодно» — я сам найду самые дешёвые направления.")
        rm, go = "dr", "go:d"
        rows = [] if codes else [[("🌍 Куда угодно", "any:1")]]
        extra = list(codes)
    rows += [[("❌ " + names.get(c, c), f"{rm}:{c}")] for c in extra]
    if codes:
        text += "\n\nВыбрано: <b>" + esc(", ".join(names.get(c, c) for c in codes)) + "</b>"
        rows.append([("Готово ➡️", go)])
    if len(s.get("hist", [])) > 1:
        rows.append([BACK_BTN])
    return text, inline(rows) if rows else None


def show_picker(chat_id, which, message_id=None):
    if not message_id:
        STATE[chat_id]["step"] = "origin" if which == "origins" else "dest"
        push_step(chat_id, "picker", which)
    text, kb = picker(chat_id, which)
    if message_id:
        params = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML"}
        if kb:
            params["reply_markup"] = kb
        tg("editMessageText", **params)
    else:
        send(chat_id, text, kb)


def add_city(chat_id, which, code, message_id):
    s = STATE[chat_id]
    name = s.get("options", {}).get(code, code).split(",")[0]
    other = s["dests"] if which == "origins" else s["origins"]
    if code in other:
        send(chat_id, "Этот город уже выбран с другой стороны маршрута 🙃 Выберите другой.")
        return
    if code not in s[which]:
        if len(s[which]) >= MAX_CITIES:
            send(chat_id, f"Можно выбрать не больше {MAX_CITIES} городов.")
            return
        s[which].append(code)
        s["names"][code] = name
    s.pop("options", None)
    tg("editMessageText", chat_id=chat_id, message_id=message_id, text=f"✅ Добавлено: {name}")
    show_picker(chat_id, which)


def ask_month(chat_id, _arg=None):
    push_step(chat_id, "ask_month")
    STATE[chat_id]["step"] = "month"
    months = months_from()
    rows = [[(month_label(m), f"m:{m}") for m in months[i:i + 3]] for i in range(0, 12, 3)]
    send(chat_id, "Шаг 3 из 8. <b>В каком месяце вылет?</b>", with_back(chat_id, rows))


def ask_day(chat_id, _arg=None):
    push_step(chat_id, "ask_day")
    STATE[chat_id]["step"] = "day"
    send(chat_id, "Шаг 4 из 8. <b>Какого числа вылет?</b>\n"
                  "Выберите день или «Весь месяц» — тогда я найду самый дешёвый день.",
         days_keyboard(STATE[chat_id]["month"][:7], "dd", chat_id=chat_id))


def ask_flex(chat_id, _arg=None):
    push_step(chat_id, "ask_flex")
    STATE[chat_id]["step"] = "flex"
    send(chat_id, "<b>Насколько гибкая дата?</b>\nЯ найду самый дешёвый день в этом диапазоне.",
         with_back(chat_id, [[("Только эта дата", "f:0")], [("± 2 дня", "f:2"), ("± 3 дня", "f:3")],
                 [("± 5 дней", "f:5"), ("± 7 дней", "f:7")]]))


def ask_return_day(chat_id, _arg=None):
    push_step(chat_id, "ask_return_day")
    s = STATE[chat_id]
    s["step"] = "rday"
    dep = s["month"]
    ret_ym = s["return_month"][:7]
    min_day = int(dep[8:10]) if len(dep) == 10 and dep[:7] == ret_ym else 1
    send(chat_id, "<b>Какого числа обратно?</b>", days_keyboard(ret_ym, "rd", min_day, chat_id=chat_id))


def ask_trip_type(chat_id, _arg=None):
    push_step(chat_id, "ask_trip_type")
    STATE[chat_id]["step"] = "trip"
    send(chat_id, "Шаг 5 из 8. <b>Какой билет нужен?</b>",
         with_back(chat_id, [[("В одну сторону", "t:one")], [("Туда и обратно", "t:round")]]))


def ask_return_month(chat_id, _arg=None):
    push_step(chat_id, "ask_return_month")
    STATE[chat_id]["step"] = "return"
    months = months_from(STATE[chat_id]["month"][:7], 6)
    rows = [[(month_label(m), f"r:{m}") for m in months[i:i + 3]] for i in range(0, 6, 3)]
    send(chat_id, "<b>В каком месяце обратно?</b>", with_back(chat_id, rows))


def ask_direct(chat_id, _arg=None):
    push_step(chat_id, "ask_direct")
    STATE[chat_id]["step"] = "direct"
    send(chat_id, "Шаг 6 из 8. <b>Пересадки?</b>",
         with_back(chat_id, [[("✈️ Только прямые", "x:1")], [("🔁 Можно с 1 пересадкой", "x:0")]]))


def ask_pax(chat_id, _arg=None):
    push_step(chat_id, "ask_pax")
    STATE[chat_id]["step"] = "pax"
    rows = [[(str(n), f"p:{n}") for n in range(1, 5)], [(str(n), f"p:{n}") for n in range(5, 9)]]
    send(chat_id, "Шаг 7 из 8. <b>Сколько пассажиров?</b>", with_back(chat_id, rows))


def ask_currency(chat_id):
    STATE[chat_id]["step"] = "currency"
    rows = [[(label, f"c:{code}")] for code, (label, _, _) in CURRENCIES.items()]
    send(chat_id, "Шаг 8 из 9. <b>В какой валюте показывать цены?</b>", inline(rows))


def ask_price(chat_id, _arg=None):
    push_step(chat_id, "ask_price")
    STATE[chat_id]["step"] = "price"
    per = " за одного человека" if STATE[chat_id].get("passengers", 1) > 1 else ""
    send(chat_id, f"Шаг 8 из 8. <b>Максимальная цена{per}?</b>\n"
                  "Напишите сумму в любой валюте, например: <i>100$</i>, <i>3500₺</i> или <i>8000₽</i>\n"
                  "Без значка — считаю в долларах.\n"
                  "Цены буду показывать сразу в рублях, долларах и лирах.", with_back(chat_id, []))


def show_places(chat_id, term, prefix):
    places = find_places(term)
    if places is None:
        send(chat_id, "⚠️ Не получилось связаться с поиском городов. Попробуйте ещё раз через минуту.")
        return
    if not places:
        send(chat_id, "Не нашла такой город 🤔 Проверьте название и напишите ещё раз.")
        return
    STATE[chat_id]["options"] = dict(places)
    rows = [[(name, f"{prefix}:{code}")] for code, name in places]
    send(chat_id, "Выберите вариант:", inline(rows))


def save_sub(chat_id, max_price):
    s = STATE.pop(chat_id)
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO subs (chat_id, origin, origin_name, dest, dest_name, month, return_month,"
            " direct, max_price, flex, passengers, currency) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (chat_id, s["origin"], s["origin_name"], s["dest"], s["dest_name"], s["month"],
             s.get("return_month"), s["direct"], max_price, s.get("flex", 0), s.get("passengers", 1),
             s.get("currency", "usd")))
        sub = conn.execute("SELECT * FROM subs WHERE id = ?", (cur.lastrowid,)).fetchone()
        send(chat_id, "✅ <b>Подписка создана!</b>\n\n" + route_label(sub) +
             f"\n\nПроверяю цены каждые {check_minutes()} мин. Сейчас посмотрю, что есть…",
             MAIN_MENU)
        process_sub(conn, sub, verbose=True)


def show_list(chat_id):
    with db() as conn:
        subs = conn.execute("SELECT * FROM subs WHERE chat_id = ? ORDER BY id", (chat_id,)).fetchall()
    if not subs:
        send(chat_id, f"Подписок пока нет. Нажмите «{BTN_ADD}».", MAIN_MENU)
        return
    send(chat_id, f"Ваши подписки ({len(subs)}):", MAIN_MENU)
    for sub in subs:
        send(chat_id, route_label(sub), inline([[("🗑 Удалить", f"del:{sub['id']}")]]))


def check_now(chat_id):
    with db() as conn:
        subs = conn.execute("SELECT * FROM subs WHERE chat_id = ? ORDER BY id", (chat_id,)).fetchall()
        if not subs:
            send(chat_id, f"Подписок пока нет. Нажмите «{BTN_ADD}».", MAIN_MENU)
            return
        send(chat_id, "🔎 Проверяю цены…")
        for sub in subs:
            process_sub(conn, sub, verbose=True)
            conn.commit()


HELP = (f"Я слежу за ценами на авиабилеты и пишу, когда билет становится дешевле вашего лимита.\n\n"
        f"«{BTN_ADD}» — задать направление, месяц и цену\n"
        f"«{BTN_LIST}» — посмотреть или удалить подписки\n"
        f"«{BTN_CHECK}» — узнать текущие цены прямо сейчас\n"
        f"«{BTN_ROUTE}» — найти самый дешёвый путь с пересадками, например Аланья → Владивосток\n"
        f"«{BTN_REPORT}» — как часто присылать отчёт о ценах")


def handle_message(msg):
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text == "/myid":
        send(chat_id, f"Ваш ID: <code>{chat_id}</code>")
        return
    if not is_allowed(chat_id):
        send(chat_id, "Это частный бот 🙂 Чтобы получить доступ, отправьте владельцу ваш ID: "
                      f"<code>{chat_id}</code>")
        return

    if text.startswith("/start"):
        STATE.pop(chat_id, None)
        send(chat_id, "Привет! ✈️\n\n" + HELP, MAIN_MENU)
        return
    if text in (BTN_CANCEL, "/cancel"):
        STATE.pop(chat_id, None)
        send(chat_id, "Отменено.", MAIN_MENU)
        return
    if text in (BTN_ADD, "/add"):
        start_add(chat_id)
        return
    if text in (BTN_ROUTE, "/route"):
        start_route(chat_id)
        return
    if text in (BTN_LIST, "/list"):
        STATE.pop(chat_id, None)
        show_list(chat_id)
        return
    if text in (BTN_CHECK, "/check"):
        STATE.pop(chat_id, None)
        check_now(chat_id)
        return
    if text in (BTN_REPORT, "/report"):
        STATE.pop(chat_id, None)
        with db() as conn:
            mode = get_report_mode(conn, chat_id)
        rows = [[(("✅ " if m == mode else "") + label.capitalize(), f"rep:{m}")] for m, label in REPORT_MODES.items()]
        send(chat_id, "📊 <b>Как часто присылать отчёт о ценах?</b>\n"
                      "В отчёте — текущая минимальная цена по каждой подписке, даже если она выше лимита.",
             inline(rows))
        return

    state = STATE.get(chat_id)
    step = state and state["step"]
    if step == "origin" and text:
        show_places(chat_id, text, "o+")
    elif step == "dest" and text:
        show_places(chat_id, text, "d+")
    elif step == "rt_from" and text:
        show_places(chat_id, text, "rfo")
    elif step == "rt_to" and text:
        show_places(chat_id, text, "rto")
    elif step == "price":
        value, cur = parse_limit(text)
        if not value or not 1 <= value <= 10_000_000:
            send(chat_id, "Напишите сумму числом, например: <i>100$</i>, <i>3500₺</i> или <i>8000₽</i>")
            return
        state["currency"] = cur
        save_sub(chat_id, value)
    elif state:
        send(chat_id, "Выберите вариант кнопкой выше 👆 или нажмите «Отмена».")
    else:
        send(chat_id, HELP, MAIN_MENU)


def ask_nearby(chat_id, which):
    push_step(chat_id, "ask_nearby", which)
    STATE[chat_id]["step"] = "nearby_" + which
    side = "вылета" if which == "origins" else "прилёта"
    send(chat_id, f"🧭 <b>Добавить аэропорты рядом с городами {side}?</b>\n"
                  "Так найдётся больше вариантов: например, к Анталье добавятся Газипаша и Даламан.",
         with_back(chat_id, [[("Нет, только выбранные", "nb:0")],
                             [("До 150 км", "nb:150"), ("До 300 км", "nb:300")]]))


STEP_FUNCS = {
    "picker": lambda chat_id, which: show_picker(chat_id, which),
    "ask_nearby": lambda chat_id, which: ask_nearby(chat_id, which),
    "ask_month": lambda chat_id, a: ask_month(chat_id),
    "ask_day": lambda chat_id, a: ask_day(chat_id),
    "ask_flex": lambda chat_id, a: ask_flex(chat_id),
    "ask_trip_type": lambda chat_id, a: ask_trip_type(chat_id),
    "ask_return_month": lambda chat_id, a: ask_return_month(chat_id),
    "ask_return_day": lambda chat_id, a: ask_return_day(chat_id),
    "ask_direct": lambda chat_id, a: ask_direct(chat_id),
    "ask_pax": lambda chat_id, a: ask_pax(chat_id),
    "ask_price": lambda chat_id, a: ask_price(chat_id),
    "rt_ask_from": lambda chat_id, a: rt_ask_from(chat_id),
    "rt_ask_to": lambda chat_id, a: rt_ask_to(chat_id),
    "rt_ask_month": lambda chat_id, a: rt_ask_month(chat_id),
    "rt_ask_day": lambda chat_id, a: rt_ask_day(chat_id),
    "rt_ask_flex": lambda chat_id, a: rt_ask_flex(chat_id),
}


def finish_cities(chat_id):
    state = STATE[chat_id]
    n = state["names"]
    state["origin"] = ",".join(state["origins"])
    state["origin_name"] = " / ".join(n.get(c, c) for c in state["origins"])
    state["dest"] = ",".join(state["dests"])
    state["dest_name"] = " / ".join(n.get(c, c) for c in state["dests"])
    ask_month(chat_id)


def handle_callback(cq):
    tg("answerCallbackQuery", callback_query_id=cq["id"])
    message = cq.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    data = cq.get("data") or ""
    if chat_id is None or not is_allowed(chat_id):
        return

    if data.startswith("rep:"):
        mode = data[4:]
        if mode in REPORT_MODES:
            set_report_mode(chat_id, mode)
            tg("editMessageText", chat_id=chat_id, message_id=message["message_id"], parse_mode="HTML",
               text=f"📊 Отчёты: <b>{REPORT_MODES[mode]}</b>")
        return

    if data.startswith("del:"):
        sub_id = int(data[4:])
        with db() as conn:
            conn.execute("DELETE FROM subs WHERE id = ? AND chat_id = ?", (sub_id, chat_id))
        tg("editMessageText", chat_id=chat_id, message_id=message["message_id"],
           text="🗑 Подписка удалена.")
        return

    state = STATE.get(chat_id)
    if not state:
        send(chat_id, f"Эта кнопка уже не активна. Начните заново: «{BTN_ADD}».", MAIN_MENU)
        return
    kind, _, value = data.partition(":")
    step = state["step"]
    if kind == "back":
        go_back(chat_id)
        return
    if state.get("mode") == "route":
        route_callback(chat_id, kind, value, state)
        return

    mid = message.get("message_id")
    if kind in ("ot", "o+", "or") and step == "origin":
        if kind == "o+":
            add_city(chat_id, "origins", value, mid)
            return
        if value in state["origins"]:
            state["origins"].remove(value)
        elif kind == "ot":
            if len(state["origins"]) >= MAX_CITIES:
                send(chat_id, f"Можно выбрать не больше {MAX_CITIES} городов.")
                return
            state["origins"].append(value)
        show_picker(chat_id, "origins", mid)
    elif kind in ("d+", "dr") and step == "dest":
        if kind == "d+":
            add_city(chat_id, "dests", value, mid)
            return
        if value in state["dests"]:
            state["dests"].remove(value)
        show_picker(chat_id, "dests", mid)
    elif kind == "go" and value == "o" and step == "origin" and state["origins"]:
        ask_nearby(chat_id, "origins")
    elif kind == "go" and value == "d" and step == "dest" and state["dests"]:
        if state["dests"] == [ANYWHERE]:
            finish_cities(chat_id)
        else:
            ask_nearby(chat_id, "dests")
    elif kind == "any" and step == "dest":
        state["dests"] = [ANYWHERE]
        state["names"][ANYWHERE] = "Куда угодно 🌍"
        finish_cities(chat_id)
    elif kind == "nb" and step in ("nearby_origins", "nearby_dests"):
        which = step.split("_")[1]
        radius = int(value) if value.isdigit() else 0
        if radius:
            added = []
            for code, name, km in nearby_cities(state[which], radius):
                other = state["dests"] if which == "origins" else state["origins"]
                if len(state[which]) >= MAX_CITIES:
                    break
                if code not in state[which] and code not in other:
                    state[which].append(code)
                    state["names"][code] = name
                    added.append(f"{name} ({km} км)")
            if added:
                send(chat_id, "🧭 Добавила аэропорты рядом: " + esc(", ".join(added)))
            else:
                send(chat_id, f"🧭 В радиусе {radius} км других аэропортов не нашла.")
        if which == "origins":
            state["step"] = "dest"
            show_picker(chat_id, "dests")
        else:
            finish_cities(chat_id)
    elif kind == "m" and step == "month":
        state["month"] = value
        state.pop("return_month", None)
        ask_day(chat_id)
    elif kind == "dd" and step == "day":
        if value == "ALL":
            state["flex"] = 0
            ask_trip_type(chat_id)
        else:
            state["month"] = value
            ask_flex(chat_id)
    elif kind == "f" and step == "flex":
        state["flex"] = int(value) if value in ("0", "2", "3", "5", "7") else 0
        ask_trip_type(chat_id)
    elif kind == "t" and step == "trip":
        if value == "round":
            ask_return_month(chat_id)
        else:
            state["return_month"] = None
            ask_direct(chat_id)
    elif kind == "r" and step == "return":
        state["return_month"] = value
        ask_return_day(chat_id)
    elif kind == "rd" and step == "rday":
        if value != "ALL":
            state["return_month"] = value
        ask_direct(chat_id)
    elif kind == "x" and step == "direct":
        state["direct"] = 1 if value == "1" else 0
        ask_pax(chat_id)
    elif kind == "p" and step == "pax":
        state["passengers"] = int(value) if value.isdigit() and 1 <= int(value) <= 9 else 1
        ask_price(chat_id)
    elif kind == "c" and step == "currency":
        state["currency"] = value if value in CURRENCIES else "usd"
        ask_price(chat_id)
    else:
        send(chat_id, "Эта кнопка уже не активна — ответьте на последний вопрос.")


def handle_update(update):
    if "message" in update:
        handle_message(update["message"])
    elif "callback_query" in update:
        handle_callback(update["callback_query"])


# ---------------------------------------------------------------- запуск

def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler(sys.stdout)],
    )
    load_settings()
    init_db()

    me = tg("getMe")
    if not me:
        print("Не получилось подключиться к Telegram. Проверьте BOT_TOKEN в settings.txt и интернет.")
        sys.exit(1)
    tg("setMyCommands", commands=[
        {"command": "add", "description": "Новая подписка"},
        {"command": "route", "description": "Построить маршрут с пересадками"},
        {"command": "list", "description": "Мои подписки"},
        {"command": "check", "description": "Проверить цены сейчас"},
        {"command": "cancel", "description": "Отменить"},
        {"command": "report", "description": "Настроить отчёты"},
        {"command": "myid", "description": "Мой ID"},
    ])
    log.info("Бот @%s запущен. Остановить: Ctrl+C", me.get("username"))

    every = check_minutes() * 60
    next_check = time.time() + 60  # первая плановая проверка через минуту после запуска
    offset = None

    while True:
        try:
            if time.time() >= next_check:
                run_all_checks()
                next_check = time.time() + every
            wait = int(max(1, min(25, next_check - time.time())))
            params = {"timeout": wait, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                params["offset"] = offset
            updates = tg("getUpdates", **params)
            if updates is None:
                time.sleep(5)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    handle_update(update)
                except Exception:
                    log.exception("Сбой при обработке сообщения")
        except KeyboardInterrupt:
            log.info("Бот остановлен.")
            break
        except Exception:
            log.exception("Непредвиденная ошибка, продолжаю через 10 секунд")
            time.sleep(10)


if __name__ == "__main__":
    main()
