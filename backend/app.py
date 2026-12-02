import os
import json
from pathlib import Path
import re
import secrets
import time
from datetime import datetime, timezone
from threading import Lock
from urllib.parse import urlencode, urlsplit
from html.parser import HTMLParser
from xml.etree import ElementTree

import requests
import psycopg
from itsdangerous import URLSafeTimedSerializer, BadData
import db
from flask import Flask, abort, redirect, request, session, render_template_string, jsonify, flash

# Login-only test. No payments, RCON credentials, or item delivery.
BASE = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
if not re.fullmatch(r"https://[a-z0-9-]+\.onrender\.com", BASE):
    raise RuntimeError("RENDER_EXTERNAL_URL must be an HTTPS onrender.com URL")
SECRET = os.environ.get("SECRET_KEY", "")
if len(SECRET) < 32:
    raise RuntimeError("Set a generated SECRET_KEY of at least 32 characters")
STEAM = "https://steamcommunity.com/openid/login"
NS = "http://specs.openid.net/auth/2.0"
SELECT = NS + "/identifier_select"
app = Flask(__name__)
app.secret_key = SECRET
app.config.update(
    SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_NAME="__Host-ark_session",
    SESSION_COOKIE_PATH="/", TRUSTED_HOSTS=[BASE.removeprefix("https://")],
    MAX_CONTENT_LENGTH=4096,
)
SHOP = "https://demonoid2003.github.io/ark-synthesis/shop/"
SHOP_ORIGIN = "https://demonoid2003.github.io"
# These short-lived grants are ONLY for the public profile display, never purchases or identity authorization.
shop_grants = {}
profile_cache = {}
pending = {}
used_nonces = {}
lock = Lock()

AVATAR_HOSTS = {"avatars.akamai.steamstatic.com", "avatars.cloudflare.steamstatic.com",
                "avatars.steamstatic.com", "avatars.fastly.steamstatic.com", "steamcdn-a.akamaihd.net",
                "cdn.akamai.steamstatic.com", "cdn.cloudflare.steamstatic.com"}

def clean_avatar(value):
    try:
        p = urlsplit(value or "")
        if p.scheme == "https" and p.hostname in AVATAR_HOSTS and not p.username and not p.password and len(value) < 500:
            return value
    except ValueError:
        pass
    return ""

class ProfileMeta(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            a = dict(attrs)
            if a.get("property") in {"og:title", "og:image"}:
                self.meta[a["property"]] = a.get("content", "")

def steam_profile(steamid):
    now = time.time()
    with lock:
        cached = profile_cache.get(steamid)
        if cached and cached[0] > now:
            return cached[1]
    result = {"steamid": steamid, "name": "", "avatar": ""}
    key = os.environ.get("STEAM_API_KEY", "")
    if key:
        try:
            r = requests.get("https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/",
                             params={"key": key, "steamids": steamid}, timeout=6)
            r.raise_for_status()
            player = next((p for p in r.json()["response"]["players"] if p.get("steamid") == steamid), {})
            result.update(name=str(player.get("personaname") or "")[:100],
                          avatar=clean_avatar(player.get("avatarmedium") or player.get("avatarfull")))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            pass
    if not result["name"] or not result["avatar"]:
        try:
            r = requests.get("https://steamcommunity.com/profiles/" + steamid + "/",
                             params={"xml": "1"}, timeout=6, headers={"Accept-Language": "en"})
            r.raise_for_status()
            try:
                root = ElementTree.fromstring(r.content)
                if root.tag == "profile" and root.findtext("steamID64") == steamid:
                    result["name"] = result["name"] or (root.findtext("steamID") or "")[:100]
                    result["avatar"] = result["avatar"] or clean_avatar(root.findtext("avatarMedium") or root.findtext("avatarFull"))
            except ElementTree.ParseError:
                parser = ProfileMeta()
                parser.feed(r.text)
                title = parser.meta.get("og:title", "")
                if title.startswith("Steam Community :: "):
                    result["name"] = result["name"] or title.removeprefix("Steam Community :: ")[:100]
                    result["avatar"] = result["avatar"] or clean_avatar(parser.meta.get("og:image"))
        except (requests.RequestException, ValueError):
            pass
    with lock:
        if len(profile_cache) >= 1000:
            profile_cache.clear()
        profile_cache[steamid] = (now + (600 if result["avatar"] else 60), result)
    return result

def clear_grant():
    token = session.pop("shop_grant", None)
    if token:
        with lock:
            shop_grants.pop(token, None)

@app.get("/shop/connect")
def shop_connect():
    steamid = session.get("steamid")
    if not steamid:
        return redirect("/login?shop=1")
    clear_grant()
    token = secrets.token_urlsafe(32)
    now = time.time()
    with lock:
        for k in list(shop_grants):
            if shop_grants[k][0] <= now:
                shop_grants.pop(k, None)
        if len(shop_grants) >= 5000:
            abort(429)
        shop_grants[token] = (now + 3600, steamid)
    session["shop_grant"] = token
    return redirect(SHOP + "#steam=" + token)

@app.post("/api/shop-profile")
def shop_profile():
    if request.headers.get("Origin") != SHOP_ORIGIN:
        abort(403)
    token = request.form.get("grant", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return jsonify({"authenticated": False}), 401
    with lock:
        record = shop_grants.get(token)
    if not record or record[0] <= time.time():
        return jsonify({"authenticated": False}), 401
    return jsonify({"authenticated": True, **steam_profile(record[1])})

PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ARK SYNTHESIS SHOP</title>
<style>*{box-sizing:border-box}body{margin:0;min-height:100vh;background:radial-gradient(ellipse at 75% 0%,#42245f,transparent 58%),#0e081a;color:#f5edff;font:16px/1.6 system-ui,sans-serif;display:grid;place-items:center;padding:24px;text-align:center}main{width:min(100%,560px);padding:clamp(22px,6vw,48px);background:#201332;border:1px solid #7952a6;border-radius:20px;box-shadow:0 12px 50px #09041288}h1{font-size:clamp(24px,5vw,36px);line-height:1.15;letter-spacing:1px}h2{color:#d9a8ff}a,button{display:inline-block;padding:12px 20px;margin:6px;color:#241036;background:#d9a8ff;text-decoration:none;border:0;border-radius:8px;font:inherit;font-weight:750;cursor:pointer}a.back{background:transparent;color:#e3c9f9;border:1px solid #7952a6}small{color:#c0add6}p{overflow-wrap:anywhere}</style>
<main><h1>Ω ARK SYNTHESIS SHOP</h1><p>Личный кабинет Steam</p>
{% if steamid %}<h2>Вход выполнен!</h2>{% if profile.avatar %}<img src="{{ profile.avatar }}" alt="Аватар Steam" width="84" height="84" referrerpolicy="no-referrer" style="border-radius:16px;border:2px solid #d9a8ff">{% endif %}{% if profile.name %}<h3>{{ profile.name }}</h3>{% endif %}<p>SteamID64: {{ steamid }}</p><form method="post" action="/logout"><input type="hidden" name="csrf" value="{{ csrf }}"><button>Выйти</button></form>{% else %}<a href="/login">Войти через Steam</a>{% endif %}{% if steamid %}<section aria-labelledby="history-title" style="border-top:1px solid #7952a6;margin-top:24px;padding-top:16px;text-align:left"><h2 id="history-title">История заказов</h2>{% for message in get_flashed_messages() %}<p role="status" style="color:#86e8b3">{{ message }}</p>{% endfor %}{% if db_error %}<p>История временно недоступна. Попробуйте обновить страницу.</p>{% elif orders %}{% for order in orders %}<article style="border:1px solid #7952a6;border-radius:10px;padding:12px;margin:10px 0"><strong>Заказ №{{ order.order_id }} · тестовый</strong><p>{{ order.created_at.strftime('%d.%m.%Y %H:%M') }} UTC<br>Сервер: {{ order.server_name or 'Не указан' }}<br>{{ order.total_kopecks // 100 }}.{{ '%02d'|format(order.total_kopecks % 100) }} ₽<br>Оплата: {{ payment_labels[order.payment_status] }}<br>Выдача: {{ delivery_labels[order.delivery_status] }}</p></article>{% endfor %}{% else %}<p>У вас пока нет заказов.</p>{% endif %}</section>{% endif %}{% if admin_access %}<p><a href="/admin">Панель администратора</a></p>{% endif %}<p><a class="back" href="{{ '/shop/connect' if steamid else 'https://demonoid2003.github.io/ark-synthesis/shop/#catalog' }}">← Вернуться в магазин</a></p><p><small>Тестовый режим — реальная оплата и выдача отключены.</small></p></main></html>"""

PAYMENT_LABELS = {"draft": "Черновик", "pending": "Ожидает оплаты", "paid": "Оплачен",
                  "failed": "Ошибка", "cancelled": "Отменён", "refunded": "Возврат"}
DELIVERY_LABELS = {"not_started": "Не начата", "queued": "В очереди", "processing": "В обработке",
                   "delivered": "Выдано", "failed": "Ошибка", "review": "Требуется проверка"}

def remember_user(steamid):
    try:
        db.record_user(steamid)
        return True
    except (psycopg.Error, RuntimeError):
        app.logger.warning("PostgreSQL user registration unavailable")
        return False

@app.get("/api/servers")
def available_servers():
    try:
        return jsonify({"servers": db.list_servers(), "mode": "test", "delivery_enabled": False})
    except (psycopg.Error, RuntimeError):
        app.logger.warning("PostgreSQL server list unavailable")
        return jsonify({"servers": [], "mode": "test", "delivery_enabled": False}), 503


CATALOG = json.loads(Path(__file__).with_name("catalog.json").read_text(encoding="utf-8"))
checkout_signer = URLSafeTimedSerializer(SECRET, salt="ark-test-checkout-v1")

def checkout_items(raw):
    if not raw or len(raw) > 2500:
        abort(400, "Invalid cart")
    parts = raw.split(",")
    if len(parts) > len(CATALOG):
        abort(400, "Too many items")
    seen = set()
    items = []
    for part in parts:
        match = re.fullmatch(r"([a-z0-9_]+):([1-9][0-9]?)", part)
        if not match:
            abort(400, "Invalid cart item")
        product_id, quantity = match.group(1), int(match.group(2))
        if product_id in seen or product_id not in CATALOG:
            abort(400, "Unknown or duplicate product")
        seen.add(product_id)
        items.append({"product_id": product_id, "quantity": quantity, **CATALOG[product_id]})
    return items

CHECKOUT_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Тестовый заказ · ARK SYNTHESIS</title><style>
*{box-sizing:border-box}body{margin:0;background:#10091d;color:#f5edff;font:16px/1.5 system-ui,sans-serif;padding:24px}main{max-width:680px;margin:32px auto;background:#211430;border:1px solid #7952a6;border-radius:20px;padding:24px}h1{color:#d9a8ff;font-size:26px}ul{padding:0;list-style:none}li{display:flex;justify-content:space-between;gap:12px;padding:12px 0;border-bottom:1px solid #503368}strong{color:#e4b7ff}button,a{display:inline-block;padding:12px 18px;margin:6px 6px 6px 0;border-radius:8px;font:inherit;font-weight:700}button{background:#d9a8ff;color:#241036;border:0;cursor:pointer}a{color:#d9a8ff}small{color:#c0add6}
</style></head><body><main><h1>Ω Тестовый заказ</h1><p>Сервер: <strong>NEW Ark Synthesis Omega Pve x10 OMEGA</strong><br>Ragnarok · PvE ×10</p><p>SteamID64: {{ steamid }}</p><ul>{% for item in items %}<li><span>{{ item.name }} × {{ item.quantity }}</span><strong>{{ (item.unit_price_kopecks * item.quantity) // 100 }} ₽</strong></li>{% endfor %}</ul><p>Итого: <strong>{{ total // 100 }} ₽</strong></p><p><small>Это только тестовый черновик. Деньги не списываются, предметы не выдаются.</small></p><form method="post" action="/checkout/test"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="ticket" value="{{ ticket }}"><button type="submit">Подтвердить тестовый заказ</button></form><a href="{{ shop }}">← Вернуться в корзину магазина</a></main></body></html>"""

@app.get("/checkout/test")
def preview_test_order():
    steamid = session.get("steamid")
    if not steamid:
        return redirect("/login?shop=1")
    raw = request.args.get("items", "")
    items = checkout_items(raw)
    ticket = checkout_signer.dumps({"steamid": steamid, "items": raw, "key": secrets.token_hex(24)})
    if not session.get("csrf"):
        session["csrf"] = secrets.token_urlsafe(32)
    return render_template_string(CHECKOUT_PAGE, steamid=steamid, items=items,
        total=sum(i["quantity"] * i["unit_price_kopecks"] for i in items),
        csrf=session["csrf"], ticket=ticket, shop=SHOP + "#catalog")

@app.post("/checkout/test")
def confirm_test_order():
    steamid = session.get("steamid")
    csrf = session.get("csrf", "")
    if not steamid or not csrf or not secrets.compare_digest(csrf, request.form.get("csrf", "")):
        abort(403)
    try:
        ticket = checkout_signer.loads(request.form.get("ticket", ""), max_age=600)
    except BadData:
        abort(400, "Checkout expired. Open your cart again.")
    if ticket.get("steamid") != steamid or not re.fullmatch(r"[a-f0-9]{48}", ticket.get("key", "")):
        abort(403)
    items = checkout_items(ticket.get("items", ""))
    try:
        order_id = db.create_test_order(steamid, ticket["key"], items)
    except (psycopg.Error, RuntimeError):
        app.logger.warning("Test checkout storage unavailable")
        abort(503, "Order storage unavailable. Retry the same confirmation.")
    flash("Тестовый заказ №" + str(order_id) + " сохранён. Оплата и выдача отключены.")
    return redirect("/#history-title", code=303)


def is_admin(steamid):
    allowed = {v.strip() for v in os.environ.get("ADMIN_STEAM_IDS", "").split(",")
               if re.fullmatch(r"[0-9]{17}", v.strip())}
    return isinstance(steamid, str) and steamid in allowed


def probe_admins():
    return [v.strip() for v in os.environ.get("ADMIN_STEAM_IDS", "").split(",")
            if re.fullmatch(r"7656119[0-9]{10}", v.strip())]

def worker_enabled():
    return len(os.environ.get("RCON_WORKER_TOKEN", "")) >= 32

def require_worker():
    expected = os.environ.get("RCON_WORKER_TOKEN", "")
    supplied = request.headers.get("Authorization", "")
    if not worker_enabled() or not secrets.compare_digest(
            supplied.encode("utf-8"), ("Bearer " + expected).encode("utf-8")):
        abort(403)

@app.post("/admin/rcon-test/<int:order_id>")
def queue_probe(order_id):
    steamid = session.get("steamid")
    csrf = session.get("csrf", "")
    if not is_admin(steamid) or not csrf or not secrets.compare_digest(csrf, request.form.get("csrf", "")):
        abort(403)
    if not worker_enabled() or order_id > 9223372036854775807:
        abort(409)
    if request.form.get("action") == "verify":
        ok = db.verify_rcon_test(order_id, steamid)
    else:
        ok = db.queue_rcon_test(order_id, steamid)
    if not ok:
        abort(409, "Test already queued or not available")
    return redirect("/admin", code=303)

@app.post("/api/worker/probe/claim")
def claim_probe():
    require_worker()
    job = db.claim_rcon_test(probe_admins())
    if not job:
        return "", 204
    return jsonify({"order_id": job["order_id"], "steamid": job["steam_id"],
                    "server": "omega_server21", "kit": "webtest", "quantity": 1})

@app.post("/api/worker/probe/report")
def report_probe():
    require_worker()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400)
    order_id, result = body.get("order_id"), body.get("result")
    if type(order_id) is not int or not 1 <= order_id <= 9223372036854775807 or result not in ("reply", "uncertain"):
        abort(400)
    if not db.report_rcon_test(order_id, result):
        abort(409)
    return jsonify({"status": "review"})

ADMIN_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Администрирование · ARK SYNTHESIS</title><style>
*{box-sizing:border-box}body{margin:0;background:#10091d;color:#f5edff;font:15px/1.5 system-ui,sans-serif}main{max-width:1180px;margin:auto;padding:24px}header{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;border-bottom:1px solid #7952a6}h1{font-size:clamp(22px,4vw,36px);color:#e5c4ff}a{color:#d9a8ff}small{color:#c0add6}.stats{display:flex;flex-wrap:wrap;gap:12px;margin:20px 0}.stat,article{background:#211430;border:1px solid #7952a6;border-radius:12px;padding:18px}.stat{flex:1;min-width:170px}.stat strong{display:block;font-size:28px;color:#d9a8ff}article{margin:12px 0}article h2{margin:0 0 8px;font-size:20px}dl{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin:12px 0}dt{color:#c0add6;font-size:12px}dd{margin:0;overflow-wrap:anywhere}ul{padding:0;list-style:none}li{display:flex;justify-content:space-between;gap:12px;border-top:1px solid #503368;padding:9px 0}.notice{border-left:3px solid #d9a8ff;padding:12px;background:#2c1a42}.next{display:inline-block;padding:12px 0}
</style></head><body><main><header><h1>Ω Панель администратора</h1><a href="/">← Личный кабинет</a></header><p class="notice">Тестовый режим. Оплата и выдача товаров отключены. Проверка RCON начисляет только 1 элемент (webtest) администратору.</p>{% if error %}<p>База временно недоступна. Обновите страницу.</p>{% else %}<section class="stats"><div class="stat"><small>Пользователи в базе</small><strong>{{ users }}</strong></div><div class="stat"><small>Тестовые заказы</small><strong>{{ count }}</strong></div><div class="stat"><small>Подключённый сервер</small><strong>Omega</strong>Server21 · Ragnarok</div></section><h2>Заказы игроков</h2>{% for o in orders %}<article><h2>Заказ №{{ o.order_id }} · тестовый</h2><dl><div><dt>SteamID64</dt><dd>{{ o.steam_id }}</dd></div><div><dt>Сервер</dt><dd>{{ o.server_name or 'Не указан' }}</dd></div><div><dt>Сумма</dt><dd>{{ money(o.total_kopecks) }}</dd></div><div><dt>Оплата</dt><dd>{{ payment_labels[o.payment_status] }}</dd></div><div><dt>Выдача</dt><dd>{{ delivery_labels[o.delivery_status] }}</dd></div><div><dt>Создан</dt><dd>{{ o.created_at.strftime('%d.%m.%Y %H:%M') }} UTC</dd></div></dl><h3>Состав заказа</h3><ul>{% for item in o['items'] %}<li><span>{{ item.product_name }} × {{ item.quantity }}<br><small>{{ item.product_id }}</small></span><strong>{{ money(item.unit_price_kopecks * item.quantity) }}</strong></li>{% else %}<li>Нет позиций</li>{% endfor %}</ul>{% if o.steam_id == admin_id %}<p>Проверка RCON: {{ probe_states.get(o.order_id, 'не запущена') }}</p>{% if worker_ready and not probe_states.get(o.order_id) %}<form method="post" action="/admin/rcon-test/{{ o.order_id }}"><input type="hidden" name="csrf" value="{{ csrf }}"><button type="submit">Начислить тестовый webtest (1 элемент)</button></form>{% elif probe_states.get(o.order_id) in ['claimed','review'] %}<form method="post" action="/admin/rcon-test/{{ o.order_id }}"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="action" value="verify"><label><input type="checkbox" required> Я получил 1 элемент через /kit webtest</label> <button type="submit">Подтвердить проверку</button></form>{% endif %}{% endif %}</article>{% else %}<p>Заказов на этой странице нет.</p>{% endfor %}{% if before %}<a class="next" href="/admin">← Новые заказы</a> {% endif %}{% if next_before %}<a class="next" href="/admin?before={{ next_before }}">Следующие 50 заказов →</a>{% endif %}{% endif %}</main></body></html>"""

@app.get("/admin")
def admin_dashboard():
    steamid = session.get("steamid")
    if not steamid:
        return redirect("/login")
    if not is_admin(steamid):
        abort(403)
    raw = request.args.get("before", "")
    if raw and (not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) > 9223372036854775807):
        abort(400)
    before = int(raw) if raw else None
    orders, more, users, count = [], False, 0, 0
    probe_states = {}
    error = False
    try:
        orders, more, users, count = db.admin_orders(before)
        probe_states = db.rcon_test_states()
    except (psycopg.Error, RuntimeError):
        app.logger.warning("Admin order list unavailable")
        error = True
    return render_template_string(ADMIN_PAGE, orders=orders, error=error,
        users=users, count=count, before=before, probe_states=probe_states,
        worker_ready=worker_enabled(), admin_id=steamid, csrf=session.get("csrf"),
        next_before=orders[-1]["order_id"] if more and orders else None,
        money=lambda n: f"{n // 100}.{n % 100:02d} ₽",
        payment_labels=PAYMENT_LABELS, delivery_labels=DELIVERY_LABELS), 503 if error else 200

@app.get("/health/db")
def database_health():
    try:
        if db.check_database():
            return jsonify({"database": "ok", "schema": "ready", "mode": "test"})
    except (psycopg.Error, RuntimeError):
        app.logger.warning("PostgreSQL health check failed")
    return jsonify({"database": "unavailable", "mode": "test"}), 503

@app.get("/")
def home():
    steamid = session.get("steamid")
    orders = []
    db_error = False
    if steamid:
        try:
            db.record_user(steamid)
            orders = db.user_orders(steamid)
        except (psycopg.Error, RuntimeError):
            db_error = True
            app.logger.warning("PostgreSQL order history unavailable")
    return render_template_string(PAGE, steamid=steamid, csrf=session.get("csrf"),
                                  profile=steam_profile(steamid) if steamid else {},
                                  orders=orders, db_error=db_error, admin_access=is_admin(steamid),
                                  payment_labels=PAYMENT_LABELS, delivery_labels=DELIVERY_LABELS)

@app.get("/login")
def login():
    now = time.time()
    state = secrets.token_urlsafe(32)
    with lock:
        for key in list(pending):
            if pending[key] < now:
                pending.pop(key, None)
        if len(pending) >= 2000:
            abort(429)
        pending[state] = now + 600
    from_shop = request.args.get("shop") == "1"
    clear_grant()
    session.clear()
    session["state"] = state
    session["from_shop"] = from_shop
    params = {"openid.ns": NS, "openid.mode": "checkid_setup",
              "openid.return_to": BASE + "/callback?state=" + state,
              "openid.realm": BASE + "/", "openid.identity": SELECT,
              "openid.claimed_id": SELECT}
    return redirect(STEAM + "?" + urlencode(params))

@app.get("/callback")
def callback():
    if any(len(request.args.getlist(k)) != 1 for k in request.args):
        abort(400, "Duplicate callback parameters")
    state = request.args.get("state", "")
    saved = session.get("state", "")
    if not state or not saved or not secrets.compare_digest(state, saved):
        abort(400, "Invalid login state. Start again.")
    with lock:
        expiry = pending.pop(state, 0)
    session.pop("state", None)
    if expiry < time.time():
        abort(400, "Login expired. Start again.")
    args = request.args.to_dict()
    if args.get("openid.mode") == "cancel":
        return redirect("/")
    if (args.get("openid.mode") != "id_res" or args.get("openid.ns") != NS
            or args.get("openid.op_endpoint") != STEAM
            or args.get("openid.return_to") != BASE + "/callback?state=" + state):
        abort(400, "Invalid Steam callback")
    required = {"op_endpoint", "return_to", "response_nonce", "assoc_handle", "claimed_id", "identity"}
    if not required.issubset(set(args.get("openid.signed", "").split(","))):
        abort(400, "Missing signed fields")
    claimed = args.get("openid.claimed_id", "")
    match = re.fullmatch(r"https?://steamcommunity\.com/openid/id/([0-9]{17})", claimed)
    if not match or args.get("openid.identity") != claimed:
        abort(400, "Invalid Steam identity")
    nonce = args.get("openid.response_nonce", "")
    try:
        stamp = datetime.strptime(nonce[:20], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        abort(400, "Invalid Steam nonce")
    now = time.time()
    if abs(now - stamp) > 600:
        abort(400, "Expired Steam response")
    with lock:
        for key in list(used_nonces):
            if used_nonces[key] < now:
                used_nonces.pop(key, None)
        if nonce in used_nonces:
            abort(400, "Repeated Steam response")
    data = {k: v for k, v in args.items() if k.startswith("openid.")}
    data["openid.mode"] = "check_authentication"
    try:
        response = requests.post(STEAM, data=data, timeout=15, allow_redirects=False)
        response.raise_for_status()
    except requests.RequestException:
        abort(502, "Steam verification unavailable. Try again.")
    if response.status_code != 200 or "is_valid:true" not in response.text.splitlines():
        abort(403, "Steam verification failed")
    with lock:
        if nonce in used_nonces:
            abort(400, "Repeated Steam response")
        if len(used_nonces) >= 10000:
            abort(429)
        used_nonces[nonce] = time.time() + 1200
    from_shop = session.get("from_shop", False)
    session.clear()
    session["steamid"] = match.group(1)
    remember_user(session["steamid"])
    session["csrf"] = secrets.token_urlsafe(32)
    return redirect("/shop/connect" if from_shop else "/")

@app.post("/logout")
def logout():
    csrf = session.get("csrf", "")
    if not csrf or not secrets.compare_digest(csrf, request.form.get("csrf", "")):
        abort(403)
    clear_grant()
    session.clear()
    return redirect(SHOP + "#steam-logout", code=303)

@app.after_request
def security_headers(response):
    if request.path == "/api/shop-profile" and request.headers.get("Origin") == SHOP_ORIGIN:
        response.headers["Access-Control-Allow-Origin"] = SHOP_ORIGIN
        response.headers["Vary"] = "Origin"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; img-src https://avatars.akamai.steamstatic.com https://avatars.cloudflare.steamstatic.com https://avatars.steamstatic.com https://avatars.fastly.steamstatic.com https://steamcdn-a.akamaihd.net https://cdn.akamai.steamstatic.com https://cdn.cloudflare.steamstatic.com; form-action 'self' https://demonoid2003.github.io; base-uri 'none'; frame-ancestors 'none'"
    return response
