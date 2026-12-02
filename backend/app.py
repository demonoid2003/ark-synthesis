import os
import re
import secrets
import time
from datetime import datetime, timezone
from threading import Lock
from urllib.parse import urlencode

import requests
from flask import Flask, abort, redirect, request, session, render_template_string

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
pending = {}
used_nonces = {}
lock = Lock()
PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ARK SYNTHESIS SHOP</title>
<style>*{box-sizing:border-box}body{margin:0;min-height:100vh;background:radial-gradient(ellipse at 75% 0%,#42245f,transparent 58%),#0e081a;color:#f5edff;font:16px/1.6 system-ui,sans-serif;display:grid;place-items:center;padding:24px;text-align:center}main{width:min(100%,560px);padding:clamp(22px,6vw,48px);background:#201332;border:1px solid #7952a6;border-radius:20px;box-shadow:0 12px 50px #09041288}h1{font-size:clamp(24px,5vw,36px);line-height:1.15;letter-spacing:1px}h2{color:#d9a8ff}a,button{display:inline-block;padding:12px 20px;margin:6px;color:#241036;background:#d9a8ff;text-decoration:none;border:0;border-radius:8px;font:inherit;font-weight:750;cursor:pointer}a.back{background:transparent;color:#e3c9f9;border:1px solid #7952a6}small{color:#c0add6}p{overflow-wrap:anywhere}</style>
<main><h1>Ω ARK SYNTHESIS SHOP</h1><p>Личный кабинет Steam</p>
{% if steamid %}<h2>Вход выполнен!</h2><p>SteamID64: {{ steamid }}</p><form method="post" action="/logout"><input type="hidden" name="csrf" value="{{ csrf }}"><button>Выйти</button></form>{% else %}<a href="/login">Войти через Steam</a>{% endif %}<p><a class="back" href="https://demonoid2003.github.io/ark-synthesis/shop/#catalog">← Вернуться в магазин</a></p><p><small>Тестовый режим — покупки и выдача отключены.</small></p></main></html>"""

@app.get("/")
def home():
    return render_template_string(PAGE, steamid=session.get("steamid"), csrf=session.get("csrf"))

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
    session.clear()
    session["state"] = state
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
    session.clear()
    session["steamid"] = match.group(1)
    session["csrf"] = secrets.token_urlsafe(32)
    return redirect("/")

@app.post("/logout")
def logout():
    csrf = session.get("csrf", "")
    if not csrf or not secrets.compare_digest(csrf, request.form.get("csrf", "")):
        abort(403)
    session.clear()
    return redirect("/")

@app.after_request
def security_headers(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    return response
