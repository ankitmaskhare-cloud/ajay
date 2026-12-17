import os
import re
import json
import time
import html
import logging
import threading
from urllib.parse import urlparse

import requests
import telebot
from telebot import types
from flask import Flask, jsonify, request, Response

# ═════════════════════════════════════════════
# CONFIG
# ═════════════════════════════════════════════
BOT_TOKEN = os.environ.get("BOT_TOKEN", "enter your bot token")
ADMIN_IDS = [8498419947, 7110890463]

STATUS_KEY = os.environ.get("STATUS_KEY", "").strip()        # optional: /status?key=...
PING_URL = (os.environ.get("PING_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
DATA_FILE = os.path.join(os.getcwd(), "monitor_data.json")

INTERVAL_CHOICES = [120, 240, 300, 600]   # seconds (Render 15 min me sula deta hai, isliye 10 min tak)
DOWN_AFTER_FAILS = 2                      # lagatar itni baar fail ho tab hi DOWN alert (jhoothe alarm se bachav)
REQUEST_TIMEOUT = 45                      # Render sleep se uthne me time leta hai

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("monitor")
bot = telebot.TeleBot(BOT_TOKEN, threaded=True)
esc = html.escape
START_TIME = time.time()
web = {"hits": 0, "last_hit": None, "self_ok": None, "self_at": None}

# ═════════════════════════════════════════════
# STORAGE (local file) + MONITOR_URLS (redeploy ke baad bhi bots wapas aa jayen)
# ═════════════════════════════════════════════
DEFAULT_DATA = {"targets": [], "interval": 240, "alerts": True, "next_id": 1}
lock = threading.RLock()


def load_data() -> dict:
    d = None
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception as e:
            logger.error("load local: %s", e)
    if not isinstance(d, dict):
        d = {}
    for k, v in DEFAULT_DATA.items():
        if k not in d or d[k] is None:
            d[k] = list(v) if isinstance(v, list) else v
    return d


data = load_data()


def save_data():
    try:
        with lock:
            snap = json.dumps(data, indent=2, ensure_ascii=False)
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            f.write(snap)
    except Exception as e:
        logger.error("save local: %s", e)


def seed_from_env():
    """Render env var MONITOR_URLS me 'Naam|url, Naam2|url2' likho. Redeploy par file ud jaye
    to bhi ye bots apne aap wapas add ho jayenge."""
    raw = os.environ.get("MONITOR_URLS", "")
    added = 0
    for part in re.split(r"[,\n]+", raw):
        part = part.strip()
        if not part:
            continue
        name, _, url_raw = part.partition("|") if "|" in part else ("", "", part)
        url = normalize_url(url_raw)
        if not url or any(t["url"] == url for t in data["targets"]):
            continue
        with lock:
            tid = data["next_id"]
            data["next_id"] = tid + 1
            data["targets"].append({
                "id": tid, "name": (name.strip() or urlparse(url).netloc.split(".")[0])[:40],
                "url": url, "active": True, "added": time.time(),
            })
        added += 1
    if added:
        save_data()
        logger.info("MONITOR_URLS se %s bots add hue", added)


# ═════════════════════════════════════════════
# HELPERS
# ═════════════════════════════════════════════
def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def fmt_dur(sec: float) -> str:
    sec = int(max(sec, 0))
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def ago(ts) -> str:
    return "abhi tak nahi" if not ts else fmt_dur(time.time() - ts) + " pehle"


def find(tid: int):
    for t in data["targets"]:
        if t["id"] == tid:
            return t
    return None


def icon(t: dict) -> str:
    if not t.get("active", True):
        return "⏸"
    up = t.get("up")
    return "🟡" if up is None else ("🟢" if up else "🔴")


def uptime_pct(t: dict) -> str:
    c = t.get("checks", 0)
    return "—" if not c else f"{t.get('ok', 0) * 100 / c:.1f}%"


def avg_ms(t: dict) -> str:
    a = t.get("avg") or []
    return "—" if not a else f"{int(sum(a) / len(a))} ms"


def notify_admins(text: str):
    for aid in ADMIN_IDS:
        try:
            bot.send_message(aid, text, parse_mode="HTML", disable_web_page_preview=True)
        except Exception as e:
            logger.warning("notify %s: %s", aid, e)


def self_status() -> str:
    if not PING_URL:
        return "OFF ⚠️ (PING_URL set karo)"
    if web.get("self_ok") is None:
        return "ON (pehla ping baaki)"
    return ("ON ✅ " if web["self_ok"] else "FAIL ❌ ") + ago(web.get("self_at"))


def normalize_url(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return None
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    p = urlparse(raw)
    return raw if p.netloc and "." in p.netloc else None


# ═════════════════════════════════════════════
# CHECK ENGINE
# ═════════════════════════════════════════════
def ping_once(url: str):
    """Returns (ok, status_code, ms, error). Koi bhi <500 jawab = server zinda."""
    start = time.time()
    try:
        r = requests.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True,
                         headers={"User-Agent": "BotMonitor/1.0"})
        ms = int((time.time() - start) * 1000)
        return r.status_code < 500, r.status_code, ms, ("" if r.status_code < 500 else f"HTTP {r.status_code}")
    except Exception as e:
        return False, None, int((time.time() - start) * 1000), str(e)[:120]


def check_target(t: dict):
    """Ek target check karo (fail par ek baar retry), stats update karo, zarurat ho to alert bhejo."""
    ok, code, ms, err = ping_once(t["url"])
    if not ok:
        time.sleep(3)
        ok, code, ms, err = ping_once(t["url"])
    now = time.time()
    alert = None
    with lock:
        t["checks"] = t.get("checks", 0) + 1
        t["last_check"] = now
        t["last_code"] = code or 0
        t["last_err"] = err
        if ok:
            t["ok"] = t.get("ok", 0) + 1
            t["last_ms"] = ms
            avg = t.get("avg") or []
            avg.append(ms)
            t["avg"] = avg[-20:]
            t["fails"] = 0
            if t.get("up") is False:
                downtime = now - (t.get("down_since") or now)
                alert = (f"🟢 <b>{esc(t['name'])} wapas ONLINE</b>\n"
                         f"⏱ Downtime: <b>{fmt_dur(downtime)}</b>\n⚡ Response: {ms} ms")
                t["last_down_dur"] = int(downtime)
            t["up"] = True
            t["down_since"] = None
        else:
            t["fails"] = t.get("fails", 0) + 1
            if t["fails"] >= DOWN_AFTER_FAILS and t.get("up") is not False:
                t["up"] = False
                t["down_since"] = now
                t["last_down"] = now
                alert = (f"🔴 <b>{esc(t['name'])} DOWN</b>\n🔗 {esc(t['url'])}\n"
                         f"❗ {esc(err or ('HTTP ' + str(code)))}")
    save_data()
    if alert and data.get("alerts", True):
        notify_admins(alert)


_busy_ids: set = set()


def run_check_async(t: dict):
    if t["id"] in _busy_ids:
        return
    _busy_ids.add(t["id"])

    def job():
        try:
            check_target(t)
        except Exception as e:
            logger.error("check %s: %s", t.get("name"), e)
        finally:
            _busy_ids.discard(t["id"])
    threading.Thread(target=job, daemon=True).start()


def scheduler():
    while True:
        try:
            interval = int(data.get("interval", 240))
            now = time.time()
            with lock:
                items = list(data["targets"])
            for t in items:
                if t.get("active", True) and now - (t.get("last_check") or 0) >= interval:
                    run_check_async(t)
        except Exception as e:
            logger.error("scheduler: %s", e)
        time.sleep(5)


# ═════════════════════════════════════════════
# TELEGRAM UI
# ═════════════════════════════════════════════
states: dict = {}


def edit_or_send(chat_id, msg_id, txt, kb=None):
    if msg_id:
        try:
            bot.edit_message_text(txt, chat_id, msg_id, parse_mode="HTML",
                                  reply_markup=kb, disable_web_page_preview=True)
            return
        except Exception as e:
            if "not modified" in str(e).lower():
                return
    bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


def counts():
    ts = data["targets"]
    up = sum(1 for t in ts if t.get("active", True) and t.get("up") is True)
    down = sum(1 for t in ts if t.get("active", True) and t.get("up") is False)
    paused = sum(1 for t in ts if not t.get("active", True))
    return up, down, paused


def show_main(chat_id, msg_id=None):
    up, down, paused = counts()
    txt = (
        "📡 <b>BOT MONITOR</b>\n\n"
        f"🟢 Online: <b>{up}</b>   🔴 Down: <b>{down}</b>   ⏸ Paused: <b>{paused}</b>\n"
        f"🤖 Total bots: <b>{len(data['targets'])}</b>\n"
        f"⏱ Check interval: <b>{int(data['interval']) // 60} min</b>\n"
        f"🔔 Alerts: <b>{'ON' if data.get('alerts', True) else 'OFF'}</b>\n"
        f"🔁 Self keep-alive: <b>{self_status()}</b>"
    )
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton("➕ Add Bot", callback_data="m_add"),
           types.InlineKeyboardButton("📋 My Bots", callback_data="m_list"))
    kb.add(types.InlineKeyboardButton("📊 Dashboard", callback_data="m_dash"),
           types.InlineKeyboardButton("🔄 Check All Now", callback_data="m_all"))
    kb.add(types.InlineKeyboardButton(f"🔔 Alerts {'ON ✅' if data.get('alerts', True) else 'OFF ❌'}",
                                      callback_data="m_alert"),
           types.InlineKeyboardButton("⏱ Interval", callback_data="m_int"))
    edit_or_send(chat_id, msg_id, txt, kb)


def show_list(chat_id, msg_id=None):
    kb = types.InlineKeyboardMarkup(row_width=1)
    if not data["targets"]:
        txt = "📋 <b>MY BOTS</b>\n\n<i>Abhi koi bot add nahi hai. ➕ Add Bot dabao.</i>"
    else:
        txt = "📋 <b>MY BOTS</b>\n\n<i>Kisi bot par dabao, uski poori detail khulegi.</i>"
        for t in data["targets"]:
            kb.add(types.InlineKeyboardButton(
                f"{icon(t)} {t['name']} · {uptime_pct(t)}", callback_data=f"t_{t['id']}"))
    kb.add(types.InlineKeyboardButton("➕ Add Bot", callback_data="m_add"))
    kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="m_main"))
    edit_or_send(chat_id, msg_id, txt, kb)


def show_target(chat_id, msg_id, tid):
    t = find(tid)
    if not t:
        show_list(chat_id, msg_id)
        return
    state = "PAUSED" if not t.get("active", True) else (
        "CHECKING..." if t.get("up") is None else ("ONLINE" if t["up"] else "DOWN"))
    txt = (
        f"{icon(t)} <b>{esc(t['name'])}</b> — {state}\n"
        f"🔗 {esc(t['url'])}\n\n"
        f"⚡ Last response: <b>{str(t.get('last_ms')) + ' ms' if t.get('last_ms') else '—'}</b>\n"
        f"📈 Avg response: <b>{avg_ms(t)}</b>\n"
        f"✅ Uptime: <b>{uptime_pct(t)}</b>  ({t.get('ok', 0)}/{t.get('checks', 0)} checks)\n"
        f"🕒 Last check: <b>{ago(t.get('last_check'))}</b>\n"
        f"🔻 Last down: <b>{ago(t.get('last_down'))}</b>"
    )
    if t.get("last_down_dur"):
        txt += f" (<b>{fmt_dur(t['last_down_dur'])}</b>)"
    if t.get("up") is False and t.get("last_err"):
        txt += f"\n❗ {esc(t['last_err'])}"
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton("🔄 Check Now", callback_data=f"tc_{tid}"),
           types.InlineKeyboardButton("▶️ Resume" if not t.get("active", True) else "⏸ Pause",
                                      callback_data=f"tt_{tid}"))
    kb.add(types.InlineKeyboardButton("🗑 Delete", callback_data=f"td_{tid}"),
           types.InlineKeyboardButton("⬅️ Back", callback_data="m_list"))
    edit_or_send(chat_id, msg_id, txt, kb)


def dashboard_text() -> str:
    up, down, paused = counts()
    lines = [f"📊 <b>LIVE DASHBOARD</b>\n🟢 {up}   🔴 {down}   ⏸ {paused}\n"]
    if not data["targets"]:
        lines.append("<i>Koi bot add nahi hai.</i>")
    for t in data["targets"]:
        ms = f"{t['last_ms']}ms" if t.get("last_ms") else "—"
        lines.append(f"{icon(t)} <b>{esc(t['name'])}</b>\n      ⚡ {ms} · ✅ {uptime_pct(t)} · 🕒 {ago(t.get('last_check'))}")
    lines.append(f"\n🔁 Self keep-alive: {self_status()}")
    lines.append(f"<i>Monitor uptime: {fmt_dur(time.time() - START_TIME)}</i>")
    return "\n".join(lines)


@bot.message_handler(commands=["start", "panel"], func=lambda m: is_admin(m.from_user.id))
def cmd_start(m):
    states.pop(m.from_user.id, None)
    show_main(m.chat.id)


@bot.message_handler(commands=["start"], func=lambda m: not is_admin(m.from_user.id))
def cmd_start_user(m):
    bot.send_message(m.chat.id, "🔒 Yeh private monitoring bot hai.")


@bot.callback_query_handler(func=lambda c: True)
def on_callback(c: types.CallbackQuery):
    uid = c.from_user.id
    if not is_admin(uid):
        bot.answer_callback_query(c.id, "❌ sirf admin", show_alert=True)
        return
    cb, chat_id, msg_id = c.data, c.message.chat.id, c.message.message_id

    try:
        if cb == "m_main":
            states.pop(uid, None)
            bot.answer_callback_query(c.id)
            show_main(chat_id, msg_id)
        elif cb == "m_list":
            states.pop(uid, None)
            bot.answer_callback_query(c.id)
            show_list(chat_id, msg_id)
        elif cb == "m_add":
            states[uid] = {"mode": "add"}
            bot.answer_callback_query(c.id)
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("❌ Cancel", callback_data="m_main"))
            edit_or_send(chat_id, msg_id,
                         "➕ <b>BOT ADD KARO</b>\n\nBot ka Render URL bhejo.\n\n"
                         "Naam ke saath:\n<code>Welcome Bot | https://mybot.onrender.com</code>\n\n"
                         "Ya sirf URL:\n<code>https://mybot.onrender.com</code>", kb)
        elif cb == "m_dash":
            bot.answer_callback_query(c.id)
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("🔄 Refresh", callback_data="m_dash"),
                   types.InlineKeyboardButton("⬅️ Back", callback_data="m_main"))
            edit_or_send(chat_id, msg_id, dashboard_text(), kb)
        elif cb == "m_all":
            n = 0
            for t in list(data["targets"]):
                if t.get("active", True):
                    t["last_check"] = 0
                    n += 1
            bot.answer_callback_query(c.id, f"🔄 {n} bots check ho rahe hain...")
        elif cb == "m_alert":
            data["alerts"] = not data.get("alerts", True)
            save_data()
            bot.answer_callback_query(c.id, "🔔 Alerts ON" if data["alerts"] else "🔕 Alerts OFF")
            show_main(chat_id, msg_id)
        elif cb == "m_int":
            bot.answer_callback_query(c.id)
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(*[types.InlineKeyboardButton(
                ("✅ " if s == data["interval"] else "") + f"{s // 60} min", callback_data=f"i_{s}")
                for s in INTERVAL_CHOICES])
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="m_main"))
            edit_or_send(chat_id, msg_id,
                         "⏱ <b>CHECK INTERVAL</b>\n\nHar kitne time me bots ko ping karein?\n"
                         "<i>Render free plan 15 min idle par sula deta hai, isliye 4-5 min best hai.</i>", kb)
        elif cb.startswith("i_"):
            val = int(cb[2:])
            if val in INTERVAL_CHOICES:
                data["interval"] = val
                save_data()
            bot.answer_callback_query(c.id, "✅ Interval set")
            show_main(chat_id, msg_id)
        elif cb.startswith("t_"):
            bot.answer_callback_query(c.id)
            show_target(chat_id, msg_id, int(cb[2:]))
        elif cb.startswith("tc_"):
            t = find(int(cb[3:]))
            if t:
                t["last_check"] = 0
                bot.answer_callback_query(c.id, "🔄 Check ho raha hai... 10-20 sec me refresh karo")
        elif cb.startswith("tt_"):
            t = find(int(cb[3:]))
            if t:
                t["active"] = not t.get("active", True)
                if t["active"]:
                    t["last_check"] = 0
                save_data()
                bot.answer_callback_query(c.id, "▶️ Resume" if t["active"] else "⏸ Paused")
                show_target(chat_id, msg_id, t["id"])
        elif cb.startswith("td_"):
            tid = int(cb[3:])
            t = find(tid)
            bot.answer_callback_query(c.id)
            if t:
                kb = types.InlineKeyboardMarkup(row_width=2)
                kb.add(types.InlineKeyboardButton("✅ Haan, delete", callback_data=f"tdy_{tid}"),
                       types.InlineKeyboardButton("❌ Nahi", callback_data=f"t_{tid}"))
                edit_or_send(chat_id, msg_id, f"🗑 <b>{esc(t['name'])}</b> delete karna hai?", kb)
        elif cb.startswith("tdy_"):
            tid = int(cb[4:])
            with lock:
                data["targets"] = [t for t in data["targets"] if t["id"] != tid]
            save_data()
            bot.answer_callback_query(c.id, "🗑 Delete ho gaya")
            show_list(chat_id, msg_id)
        else:
            bot.answer_callback_query(c.id)
    except Exception as e:
        logger.error("callback %s: %s", cb, e)
        try:
            bot.answer_callback_query(c.id, "⚠️ Error aaya, dobara try karo")
        except Exception:
            pass


@bot.message_handler(content_types=["text"],
                     func=lambda m: is_admin(m.from_user.id) and states.get(m.from_user.id, {}).get("mode") == "add")
def on_add_input(m: types.Message):
    uid = m.from_user.id
    raw = (m.text or "").strip()
    name, url_raw = (raw.split("|", 1) if "|" in raw else ("", raw))
    url = normalize_url(url_raw)
    if not url:
        bot.send_message(m.chat.id, "❌ URL sahi nahi hai. Jaise: https://mybot.onrender.com")
        return
    name = name.strip() or urlparse(url).netloc.split(".")[0]
    if any(t["url"] == url for t in data["targets"]):
        bot.send_message(m.chat.id, "ℹ️ Yeh URL pehle se list me hai.")
        return

    wait = bot.send_message(m.chat.id, "⏳ Test ping kar raha hu (Render so raha ho to 30-40 sec lag sakte hain)...")
    ok, code, ms, err = ping_once(url)
    if not ok:
        bot.edit_message_text(
            f"❌ Yeh URL jawab nahi de raha.\n<code>{esc(err or code)}</code>\n\nURL check karke dobara bhejo.",
            m.chat.id, wait.message_id, parse_mode="HTML")
        return

    with lock:
        tid = data["next_id"]
        data["next_id"] = tid + 1
        now = time.time()
        data["targets"].append({
            "id": tid, "name": name[:40], "url": url, "active": True, "up": True,
            "checks": 1, "ok": 1, "fails": 0, "last_ms": ms, "avg": [ms],
            "last_check": now, "last_code": code, "added": now,
        })
    save_data()
    states.pop(uid, None)
    bot.edit_message_text(f"✅ <b>{esc(name)}</b> add ho gaya aur monitoring start!\n⚡ Response: {ms} ms",
                          m.chat.id, wait.message_id, parse_mode="HTML")
    show_main(m.chat.id)


# ═════════════════════════════════════════════
# WEB (Render keep-alive + web dashboard)
# ═════════════════════════════════════════════
flask_app = Flask(__name__)


@flask_app.route("/")
def home():
    return "ok"


@flask_app.route("/health")
def health():
    web["hits"] += 1
    web["last_hit"] = time.time()
    return jsonify(status="ok", uptime=int(time.time() - START_TIME), bots=len(data["targets"]))


@flask_app.route("/status")
def status():
    if STATUS_KEY and request.args.get("key") != STATUS_KEY:
        return Response("Unauthorized", status=401)
    up, down, paused = counts()
    rows = ""
    for t in data["targets"]:
        cls = "p" if not t.get("active", True) else ("u" if t.get("up") else ("d" if t.get("up") is False else ""))
        ms = f"{t['last_ms']} ms" if t.get("last_ms") else "—"
        rows += (f"<tr class='{cls}'><td>{icon(t)} {esc(t['name'])}</td><td>{ms}</td><td>{avg_ms(t)}</td>"
                 f"<td>{uptime_pct(t)}</td><td>{ago(t.get('last_check'))}</td><td>{ago(t.get('last_down'))}</td></tr>")
    if not rows:
        rows = "<tr><td colspan=6>Koi bot add nahi hai</td></tr>"
    page = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="15"><title>Bot Monitor</title>
<style>
body{{margin:0;background:#0f1419;color:#e6edf3;font-family:system-ui,sans-serif;padding:16px}}
h1{{font-size:20px;margin:0 0 12px}}
.s{{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}}
.b{{background:#1a2128;border-radius:10px;padding:10px 16px}}.b b{{font-size:20px;display:block}}
.u b{{color:#2ea043}}.d b{{color:#f85149}}.p b{{color:#d29922}}
.w{{overflow-x:auto}}table{{width:100%;border-collapse:collapse;background:#1a2128;border-radius:10px;overflow:hidden}}
th,td{{padding:10px 12px;text-align:left;white-space:nowrap;font-size:14px}}
th{{background:#222c35;color:#8b98a5;font-weight:600;font-size:12px}}
tr.d td{{background:#3a1d1f}}tr.p td{{color:#8b98a5}}
.f{{margin-top:12px;font-size:12px;color:#8b98a5}}
</style></head><body><h1>📡 Bot Monitor — Live</h1>
<div class="s"><div class="b u">Online<b>{up}</b></div><div class="b d">Down<b>{down}</b></div>
<div class="b p">Paused<b>{paused}</b></div><div class="b">Interval<b>{int(data['interval'])//60} min</b></div>
<div class="b">Self keep-alive<b style="font-size:14px">{esc(self_status())}</b></div></div>
<div class="w"><table><tr><th>BOT</th><th>LAST</th><th>AVG</th><th>UPTIME</th><th>CHECKED</th><th>LAST DOWN</th></tr>{rows}</table></div>
<div class="f">Monitor uptime: {fmt_dur(time.time() - START_TIME)} · Har 15 sec me refresh</div></body></html>"""
    return Response(page, mimetype="text/html")


def self_pinger():
    """Monitor bot khud na soye, isliye apne hi URL ko ping karta rehta hai."""
    if not PING_URL:
        logger.info("self_pinger band: RENDER_EXTERNAL_URL / PING_URL nahi mila")
        return
    while True:
        time.sleep(240)
        try:
            r = requests.get(PING_URL + "/health", timeout=20)
            web.update(self_ok=r.ok, self_at=time.time())
        except Exception as e:
            web.update(self_ok=False, self_at=time.time())
            logger.warning("self ping: %s", e)


def run_web():
    flask_app.run("0.0.0.0", port=int(os.environ.get("PORT", 8000)), threaded=True)


if __name__ == "__main__":
    logger.info("monitor starting...")
    seed_from_env()
    threading.Thread(target=run_web, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=self_pinger, daemon=True).start()
    try:
        bot.get_me()
    except Exception as e:
        logger.error(e)
    bot.infinity_polling(timeout=20, long_polling_timeout=10)
