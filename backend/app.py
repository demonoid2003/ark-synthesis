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
PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<title>ARK SYNTHESIS SHOP</title>
<style>body{background:#101820;color:#eee;font:18px Arial;text-align:center;padding:80px 15px}a{display:inline-block;background:#24566b;padding:15px 25px;color:white;text-decoration:none;border-radius:8px}small{color:#aaa}</style>
<h1>ARK SYNTHESIS SHOP</h1><p>Проверка авторизации через HTTPS</p>
{% if steamid %}<h2>Вход выполнен!</h2><p>SteamID64: {{ steamid }}</p><form method="post" action="/logout"><input type="hidden" name="csrf" value="{{ csrf }}"><button>Выйти</button></form>{% else %}<a href="/login">Войти через Steam</a>{% endif %}<p><small>Тестовый режим — покупки и выдача отключены.</small></p></html>"""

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
