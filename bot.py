import os
import re
import json
import time
import html
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests
import telebot
from telebot import types
from flask import Flask, jsonify, request, Response

# ═════════════════════════════════════════════
# CONFIG
# ═════════════════════════════════════════════
BOT_TOKEN = os.environ.get("BOT_TOKEN", "9275997594:AAFy22R673O0nAufbs0zYJ6KWjTbpCYcP6E")
ADMIN_IDS = [8498419947]

STATUS_KEY = os.environ.get("STATUS_KEY", "").strip()        # optional: /status?key=...


def _resolve_ping_url() -> str:
    raw = (
        os.environ.get("PING_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or os.environ.get("KOYEB_PUBLIC_DOMAIN")
        or os.environ.get("RAILWAY_PUBLIC_DOMAIN")
        or ""
    ).strip().rstrip("/")
    if raw and not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    return raw


PING_URL = _resolve_ping_url()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.environ.get("DATA_FILE") or os.path.join(BASE_DIR, "monitor_data.json")

INTERVAL_CHOICES = [60, 120, 180, 240, 300]  # 1m - 5m (Render 15m idle sleep se safe margin)
DOWN_AFTER_FAILS = 2                         # lagatar fail par hi DOWN alert (false alarm se bachav)
CONNECT_TIMEOUT = 15                         # TCP/TLS connect timeout
READ_TIMEOUT = 65                            # Render cold-start wake-up ke liye lamba read timeout
WAKE_RETRIES = 4                             # sleeping bot ko jagane ke liye max attempts
WAKE_BACKOFFS = [5, 8, 12]                   # attempts ke beech wait (seconds)
SELF_PING_INTERVAL = 180                     # har 3 min me self keep-alive
BUSY_STALE_SEC = 360                         # stuck check lock auto-release limit

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache, no-store, max-age=0",
    "Pragma": "no-cache",
}

SPINUP_MARKERS = (
    "application is starting",
    "service is starting",
    "spinning up",
    "please wait while your service",
    "render.com/docs/free",
)

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("monitor")

bot = telebot.TeleBot(BOT_TOKEN, threaded=True, num_threads=8)
esc = html.escape
START_TIME = time.time()
web = {"hits": 0, "last_hit": None, "self_ok": None, "self_at": None, "self_err": ""}

# ═════════════════════════════════════════════
# STORAGE (atomic local JSON) + MONITOR_URLS
# ═════════════════════════════════════════════
DEFAULT_DATA = {"targets": [], "interval": 180, "alerts": True, "next_id": 1}
lock = threading.RLock()
_thread_local = threading.local()
_executor = ThreadPoolExecutor(max_workers=10, thread_name_prefix="chk")
_busy: dict = {}


def get_session() -> requests.Session:
    s = getattr(_thread_local, "session", None)
    if s is None:
        s = requests.Session()
        s.headers.update(BROWSER_HEADERS)
        _thread_local.session = s
    return s


def load_data() -> dict:
    d = None
    for path in (DATA_FILE, DATA_FILE + ".bak"):
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    break
            except Exception as e:
                logger.error("load %s: %s", path, e)
                d = None
    if not isinstance(d, dict):
        d = {}
    for k, v in DEFAULT_DATA.items():
        if k not in d or d[k] is None:
            d[k] = list(v) if isinstance(v, list) else v
    try:
        d["interval"] = max(60, min(int(d["interval"]), 600))
    except Exception:
        d["interval"] = DEFAULT_DATA["interval"]
    return d


data = load_data()


def save_data():
    try:
        with lock:
            snap = json.dumps(data, indent=2, ensure_ascii=False)
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(snap)
        if os.path.exists(DATA_FILE):
            try:
                with open(DATA_FILE, "r", encoding="utf-8") as src, open(DATA_FILE + ".bak", "w", encoding="utf-8") as dst:
                    dst.write(src.read())
            except Exception:
                pass
        os.replace(tmp, DATA_FILE)
    except Exception as e:
        logger.error("save local: %s", e)


def normalize_url(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return None
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    p = urlparse(raw)
    return raw if p.netloc and "." in p.netloc else None


def new_target_entry(tid: int, name: str, url: str, ok_init=None, ms=None, code=0) -> dict:
    now = time.time()
    return {
        "id": tid,
        "name": (name.strip() or urlparse(url).netloc.split(".")[0])[:40],
        "url": url,
        "active": True,
        "up": ok_init,
        "checks": 1 if ok_init is not None else 0,
        "ok": 1 if ok_init is True else 0,
        "fails": 0 if ok_init is not False else 1,
        "last_ms": ms,
        "avg": [ms] if ms else [],
        "last_check": now if ok_init is not None else 0,
        "last_code": code,
        "last_err": "",
        "added": now,
    }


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
        if not url:
            continue
        with lock:
            if any(t["url"] == url for t in data["targets"]):
                continue
            tid = data["next_id"]
            data["next_id"] = tid + 1
            data["targets"].append(new_target_entry(tid, name, url))
        added += 1
    if added:
        save_data()
        logger.info("MONITOR_URLS se %s bots add hue", added)


def export_monitor_urls() -> str:
    with lock:
        parts = [f"{t['name']}|{t['url']}" for t in data["targets"]]
    return ", ".join(parts)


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
    with lock:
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
        return "STARTING..."
    base = ("ON ✅ " if web["self_ok"] else "FAIL ❌ ") + ago(web.get("self_at"))
    if not web["self_ok"] and web.get("self_err"):
        base += f" ({web['self_err'][:40]})"
    return base


# ═════════════════════════════════════════════
# CHECK & WAKE-UP ENGINE
# ═════════════════════════════════════════════
def _is_spinup_page(status_code: int, headers: dict, snippet: str) -> bool:
    routing = (headers.get("x-render-routing") or "").lower()
    if routing in ("dynamic-spinup", "no-server"):
        return True
    if status_code in (502, 503, 504, 520, 521, 522, 523, 524):
        return True
    low = snippet.lower()
    if "render" in low and any(m in low for m in SPINUP_MARKERS):
        return True
    return False


def ping_once(url: str):
    """Returns (ok, status_code, ms, error). <500 aur non-spinup jawab = server zinda."""
    start = time.time()
    r = None
    try:
        sess = get_session()
        r = sess.get(
            url,
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            allow_redirects=True,
            stream=True,
        )
        chunk = b""
        try:
            chunk = next(r.iter_content(4096), b"") or b""
        except Exception:
            pass
        ms = int((time.time() - start) * 1000)
        snippet = chunk.decode("utf-8", errors="ignore")
        if _is_spinup_page(r.status_code, r.headers, snippet):
            return False, r.status_code, ms, f"Spinning up / HTTP {r.status_code}"
        if r.status_code < 500:
            return True, r.status_code, ms, ""
        return False, r.status_code, ms, f"HTTP {r.status_code}"
    except requests.exceptions.Timeout:
        ms = int((time.time() - start) * 1000)
        return False, None, ms, f"Timeout ({int(ms / 1000)}s)"
    except Exception as e:
        ms = int((time.time() - start) * 1000)
        return False, None, ms, str(e)[:120]
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass


def wake_and_ping(url: str, attempts: int = WAKE_RETRIES, on_retry=None):
    """Sleeping bot ko jagane ke liye progressive retries ke saath ping karta hai."""
    attempts = max(1, attempts)
    last_res = (False, None, 0, "Unknown error")
    for idx in range(1, attempts + 1):
        ok, code, ms, err = ping_once(url)
        last_res = (ok, code, ms, err)
        if ok:
            return ok, code, ms, "", idx
        if idx < attempts:
            wait_s = WAKE_BACKOFFS[min(idx - 1, len(WAKE_BACKOFFS) - 1)]
            if on_retry:
                try:
                    on_retry(idx, attempts, err, wait_s)
                except Exception:
                    pass
            time.sleep(wait_s)
    return last_res[0], last_res[1], last_res[2], last_res[3], attempts


def check_target(t: dict, force_wake: bool = False):
    """Target check/wake karo, stats update karo, aur state change par alert bhejo."""
    with lock:
        url = t["url"]
        tid = t["id"]
        was_up = t.get("up")

    attempts = WAKE_RETRIES if (force_wake or was_up is not True) else 3
    ok, code, ms, err, used = wake_and_ping(url, attempts=attempts)
    now = time.time()
    alert = None

    with lock:
        target = find(tid)
        if target is None:
            return
        target["checks"] = target.get("checks", 0) + 1
        target["last_check"] = now
        target["last_code"] = code or 0
        target["last_err"] = err
        target["last_attempts"] = used
        if ok:
            target["ok"] = target.get("ok", 0) + 1
            target["last_ms"] = ms
            avg = target.get("avg") or []
            avg.append(ms)
            target["avg"] = avg[-20:]
            target["fails"] = 0
            if used > 1:
                target["last_woke"] = now
                logger.info("%s woke up in %d attempts (%d ms)", target["name"], used, ms)
            if target.get("up") is False:
                downtime = now - (target.get("down_since") or now)
                alert = (
                    f"🟢 <b>{esc(target['name'])} wapas ONLINE</b>\n"
                    f"⏱ Downtime: <b>{fmt_dur(downtime)}</b>\n"
                    f"⚡ Response: {ms} ms (attempts: {used})"
                )
                target["last_down_dur"] = int(downtime)
            target["up"] = True
            target["down_since"] = None
        else:
            target["fails"] = target.get("fails", 0) + 1
            if target["fails"] >= DOWN_AFTER_FAILS and target.get("up") is not False:
                target["up"] = False
                target["down_since"] = now
                target["last_down"] = now
                alert = (
                    f"🔴 <b>{esc(target['name'])} DOWN</b>\n"
                    f"🔗 {esc(target['url'])}\n"
                    f"❗ {esc(err or ('HTTP ' + str(code)))} ({used} attempts)"
                )
    save_data()
    if alert and data.get("alerts", True):
        notify_admins(alert)


def run_check_async(t: dict, force_wake: bool = False) -> bool:
    tid = t["id"]
    now = time.time()
    with lock:
        started = _busy.get(tid)
        if started is not None and (now - started) < BUSY_STALE_SEC:
            return False
        _busy[tid] = now

    def job():
        try:
            check_target(t, force_wake=force_wake)
        except Exception as e:
            logger.error("check %s: %s", t.get("name"), e)
        finally:
            with lock:
                _busy.pop(tid, None)

    _executor.submit(job)
    return True


def scheduler():
    while True:
        try:
            interval = int(data.get("interval", 180))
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
            bot.edit_message_text(
                txt, chat_id, msg_id, parse_mode="HTML",
                reply_markup=kb, disable_web_page_preview=True,
            )
            return
        except Exception as e:
            if "not modified" in str(e).lower():
                return
    try:
        bot.send_message(
            chat_id, txt, parse_mode="HTML",
            reply_markup=kb, disable_web_page_preview=True,
        )
    except Exception as e:
        logger.error("send_message: %s", e)


def counts():
    with lock:
        ts = list(data["targets"])
    up = sum(1 for t in ts if t.get("active", True) and t.get("up") is True)
    down = sum(1 for t in ts if t.get("active", True) and t.get("up") is False)
    paused = sum(1 for t in ts if not t.get("active", True))
    return up, down, paused


def show_main(chat_id, msg_id=None):
    up, down, paused = counts()
    with lock:
        total = len(data["targets"])
        interval = int(data["interval"])
        alerts = data.get("alerts", True)
    txt = (
        "📡 <b>BOT MONITOR</b>\n\n"
        f"🟢 Online: <b>{up}</b>   🔴 Down: <b>{down}</b>   ⏸ Paused: <b>{paused}</b>\n"
        f"🤖 Total bots: <b>{total}</b>\n"
        f"⏱ Check interval: <b>{interval // 60} min</b>\n"
        f"🔔 Alerts: <b>{'ON' if alerts else 'OFF'}</b>\n"
        f"🔁 Self keep-alive: <b>{esc(self_status())}</b>"
    )
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton("➕ Add Bot", callback_data="m_add"),
           types.InlineKeyboardButton("📋 My Bots", callback_data="m_list"))
    kb.add(types.InlineKeyboardButton("📊 Dashboard", callback_data="m_dash"),
           types.InlineKeyboardButton("⚡ Wake / Check All", callback_data="m_all"))
    kb.add(types.InlineKeyboardButton(f"🔔 Alerts {'ON ✅' if alerts else 'OFF ❌'}",
                                      callback_data="m_alert"),
           types.InlineKeyboardButton("⏱ Interval", callback_data="m_int"))
    kb.add(types.InlineKeyboardButton("📤 Backup / Env", callback_data="m_export"))
    edit_or_send(chat_id, msg_id, txt, kb)


def show_list(chat_id, msg_id=None):
    kb = types.InlineKeyboardMarkup(row_width=1)
    with lock:
        targets = list(data["targets"])
    if not targets:
        txt = "📋 <b>MY BOTS</b>\n\n<i>Abhi koi bot add nahi hai. ➕ Add Bot dabao.</i>"
    else:
        txt = "📋 <b>MY BOTS</b>\n\n<i>Kisi bot par dabao, uski poori detail khulegi.</i>"
        for t in targets:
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
    with lock:
        t = dict(t)
    busy_now = tid in _busy
    state = "PAUSED" if not t.get("active", True) else (
        "WAKING / CHECKING..." if busy_now else (
            "CHECKING..." if t.get("up") is None else ("ONLINE" if t["up"] else "DOWN")))
    txt = (
        f"{icon(t)} <b>{esc(t['name'])}</b> — {state}\n"
        f"🔗 {esc(t['url'])}\n\n"
        f"⚡ Last response: <b>{str(t.get('last_ms')) + ' ms' if t.get('last_ms') else '—'}</b>"
        f" (HTTP {t.get('last_code') or '—'})\n"
        f"📈 Avg response: <b>{avg_ms(t)}</b>\n"
        f"✅ Uptime: <b>{uptime_pct(t)}</b>  ({t.get('ok', 0)}/{t.get('checks', 0)} checks)\n"
        f"🕒 Last check: <b>{ago(t.get('last_check'))}</b>\n"
        f"🔻 Last down: <b>{ago(t.get('last_down'))}</b>"
    )
    if t.get("last_down_dur"):
        txt += f" (<b>{fmt_dur(t['last_down_dur'])}</b>)"
    if t.get("last_err"):
        txt += f"\n❗ Last error: {esc(t['last_err'])}"
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton("⚡ Wake / Check", callback_data=f"tc_{tid}"),
           types.InlineKeyboardButton("▶️ Resume" if not t.get("active", True) else "⏸ Pause",
                                      callback_data=f"tt_{tid}"))
    kb.add(types.InlineKeyboardButton("🗑 Delete", callback_data=f"td_{tid}"),
           types.InlineKeyboardButton("⬅️ Back", callback_data="m_list"))
    edit_or_send(chat_id, msg_id, txt, kb)


def dashboard_text() -> str:
    up, down, paused = counts()
    with lock:
        targets = list(data["targets"])
    lines = [f"📊 <b>LIVE DASHBOARD</b>\n🟢 {up}   🔴 {down}   ⏸ {paused}\n"]
    if not targets:
        lines.append("<i>Koi bot add nahi hai.</i>")
    for t in targets:
        ms = f"{t['last_ms']}ms" if t.get("last_ms") else "—"
        tag = " ⏳" if t["id"] in _busy else ""
        lines.append(
            f"{icon(t)} <b>{esc(t['name'])}</b>{tag}\n"
            f"      ⚡ {ms} · ✅ {uptime_pct(t)} · 🕒 {ago(t.get('last_check'))}"
        )
    lines.append(f"\n🔁 Self keep-alive: {esc(self_status())}")
    lines.append(f"<i>Monitor uptime: {fmt_dur(time.time() - START_TIME)}</i>")
    return "\n".join(lines)


@bot.message_handler(commands=["start", "panel"], func=lambda m: is_admin(m.from_user.id))
def cmd_start(m):
    states.pop(m.from_user.id, None)
    show_main(m.chat.id)


@bot.message_handler(commands=["wake"], func=lambda m: is_admin(m.from_user.id))
def cmd_wake(m):
    n = 0
    with lock:
        items = [t for t in data["targets"] if t.get("active", True)]
    for t in items:
        if run_check_async(t, force_wake=True):
            n += 1
    bot.send_message(m.chat.id, f"⚡ {n} bots ko wake-up ping bhej diya gaya hai! 30-90 sec me /status dekho.")


@bot.message_handler(commands=["status"], func=lambda m: is_admin(m.from_user.id))
def cmd_status(m):
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("🔄 Refresh", callback_data="m_dash"),
           types.InlineKeyboardButton("🏠 Menu", callback_data="m_main"))
    bot.send_message(m.chat.id, dashboard_text(), parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


@bot.message_handler(commands=["export"], func=lambda m: is_admin(m.from_user.id))
def cmd_export(m):
    val = export_monitor_urls()
    if not val:
        bot.send_message(m.chat.id, "ℹ️ Abhi koi bot add nahi hai.")
        return
    bot.send_message(
        m.chat.id,
        "📤 <b>Render Env Var Backup</b>\n\nRender Dashboard → Environment → <code>MONITOR_URLS</code> me yeh paste karo:\n\n"
        f"<code>{esc(val)}</code>",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["start"], func=lambda m: not is_admin(m.from_user.id))
def cmd_start_user(m):
    bot.send_message(m.chat.id, "🔒 Yeh private monitoring bot hai.")


def _add_prompt_text() -> str:
    return (
        "➕ <b>BOT ADD KARO</b>\n\n"
        "Bot ka Render URL bhejo.\n\n"
        "Naam ke saath:\n<code>Welcome Bot | https://mybot.onrender.com</code>\n\n"
        "Ya sirf URL:\n<code>https://mybot.onrender.com</code>\n\n"
        "<i>Tip: Ek saath multiple URLs (alag line me) bhi bhej sakte ho!</i>"
    )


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
            edit_or_send(chat_id, msg_id, _add_prompt_text(), kb)
        elif cb == "m_dash":
            bot.answer_callback_query(c.id)
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("🔄 Refresh", callback_data="m_dash"),
                   types.InlineKeyboardButton("⚡ Wake All", callback_data="m_all"))
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="m_main"))
            edit_or_send(chat_id, msg_id, dashboard_text(), kb)
        elif cb == "m_all":
            n = 0
            with lock:
                items = [t for t in data["targets"] if t.get("active", True)]
            for t in items:
                if run_check_async(t, force_wake=True):
                    n += 1
            bot.answer_callback_query(c.id, f"⚡ {n} bots wake/check ho rahe hain...")
        elif cb == "m_alert":
            with lock:
                data["alerts"] = not data.get("alerts", True)
                alerts_on = data["alerts"]
            save_data()
            bot.answer_callback_query(c.id, "🔔 Alerts ON" if alerts_on else "🔕 Alerts OFF")
            show_main(chat_id, msg_id)
        elif cb == "m_int":
            bot.answer_callback_query(c.id)
            cur = int(data.get("interval", 180))
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(*[types.InlineKeyboardButton(
                ("✅ " if s == cur else "") + f"{s // 60} min", callback_data=f"i_{s}")
                for s in INTERVAL_CHOICES])
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="m_main"))
            edit_or_send(
                chat_id, msg_id,
                "⏱ <b>CHECK INTERVAL</b>\n\nHar kitne time me bots ko ping karein?\n"
                "<i>Render free plan 15 min idle par sula deta hai, isliye 2–4 min best hai.</i>", kb
            )
        elif cb.startswith("i_"):
            val = int(cb[2:])
            if val in INTERVAL_CHOICES:
                with lock:
                    data["interval"] = val
                save_data()
            bot.answer_callback_query(c.id, "✅ Interval set")
            show_main(chat_id, msg_id)
        elif cb == "m_export":
            bot.answer_callback_query(c.id)
            val = export_monitor_urls()
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="m_main"))
            txt = (
                "📤 <b>BACKUP (MONITOR_URLS)</b>\n\n"
                "Render Env Var <code>MONITOR_URLS</code> me yeh save kar do taki redeploy par bots na udein:\n\n"
                f"<code>{esc(val) if val else 'Abhi koi bot nahi hai'}</code>"
            )
            edit_or_send(chat_id, msg_id, txt, kb)
        elif cb == "add_force":
            pending = states.pop(uid, None) or {}
            if pending.get("mode") == "add_pending" and pending.get("url"):
                url = pending["url"]
                name = pending["name"]
                with lock:
                    if not any(t["url"] == url for t in data["targets"]):
                        tid = data["next_id"]
                        data["next_id"] = tid + 1
                        entry = new_target_entry(tid, name, url, ok_init=False, ms=None, code=0)
                        entry["last_err"] = pending.get("err", "")
                        data["targets"].append(entry)
                    else:
                        entry = None
                if entry:
                    save_data()
                    run_check_async(entry, force_wake=True)
                bot.answer_callback_query(c.id, "✅ Force add ho gaya!")
                edit_or_send(chat_id, msg_id, f"✅ <b>{esc(name)}</b> add ho gaya! Background me wake-up chalu hai.")
                show_main(chat_id)
            else:
                bot.answer_callback_query(c.id, "Session expire ho gaya, dobara bhejo")
        elif cb.startswith("t_"):
            bot.answer_callback_query(c.id)
            show_target(chat_id, msg_id, int(cb[2:]))
        elif cb.startswith("tc_"):
            t = find(int(cb[3:]))
            if t:
                started = run_check_async(t, force_wake=True)
                bot.answer_callback_query(
                    c.id,
                    "⚡ Wake-up & check chalu hai... 15-40 sec me refresh karo" if started else "⏳ Check pehle se chal raha hai",
                )
        elif cb.startswith("tt_"):
            tid = int(cb[3:])
            with lock:
                t = find(tid)
                if t:
                    t["active"] = not t.get("active", True)
                    active_now = t["active"]
                else:
                    active_now = None
            if t:
                save_data()
                if active_now:
                    run_check_async(t, force_wake=True)
                bot.answer_callback_query(c.id, "▶️ Resume" if active_now else "⏸ Paused")
                show_target(chat_id, msg_id, tid)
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
                _busy.pop(tid, None)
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


@bot.message_handler(
    content_types=["text"],
    func=lambda m: is_admin(m.from_user.id) and states.get(m.from_user.id, {}).get("mode") in ("add", "add_pending"),
)
def on_add_input(m: types.Message):
    uid = m.from_user.id
    raw = (m.text or "").strip()
    parts = [p.strip() for p in re.split(r"[\n,]+", raw) if p.strip()]
    if not parts:
        bot.send_message(m.chat.id, "❌ URL sahi nahi hai. Jaise: https://mybot.onrender.com")
        return

    if len(parts) > 1:
        added_entries = []
        skipped = 0
        for part in parts:
            name, _, url_raw = part.partition("|") if "|" in part else ("", "", part)
            url = normalize_url(url_raw)
            if not url:
                skipped += 1
                continue
            with lock:
                if any(t["url"] == url for t in data["targets"]):
                    skipped += 1
                    continue
                tid = data["next_id"]
                data["next_id"] = tid + 1
                entry = new_target_entry(tid, name, url)
                data["targets"].append(entry)
                added_entries.append(entry)
        if added_entries:
            save_data()
            for entry in added_entries:
                run_check_async(entry, force_wake=True)
        states.pop(uid, None)
        bot.send_message(
            m.chat.id,
            f"✅ <b>{len(added_entries)}</b> bots add ho gaye aur wake-up start!\n"
            + (f"⏭ Skipped (invalid/duplicate): {skipped}" if skipped else ""),
            parse_mode="HTML",
        )
        show_main(m.chat.id)
        return

    part = parts[0]
    name, _, url_raw = part.partition("|") if "|" in part else ("", "", part)
    url = normalize_url(url_raw)
    if not url:
        bot.send_message(m.chat.id, "❌ URL sahi nahi hai. Jaise: https://mybot.onrender.com")
        return
    name = (name.strip() or urlparse(url).netloc.split(".")[0])[:40]
    with lock:
        if any(t["url"] == url for t in data["targets"]):
            bot.send_message(m.chat.id, "ℹ️ Yeh URL pehle se list me hai.")
            return

    wait = bot.send_message(
        m.chat.id,
        "⏳ Test ping & wake-up chalu hai...\n<i>Agar bot so raha hai to 60–120 sec lag sakte hain.</i>",
        parse_mode="HTML",
    )

    def on_retry(attempt, total, err, wait_s):
        try:
            bot.edit_message_text(
                f"⏳ Bot shayad so raha hai, jaga raha hu...\n"
                f"Attempt {attempt}/{total} fail (<code>{esc(err)}</code>) · {wait_s}s baad retry",
                m.chat.id, wait.message_id, parse_mode="HTML",
            )
        except Exception:
            pass

    ok, code, ms, err, used = wake_and_ping(url, attempts=3, on_retry=on_retry)
    if not ok:
        states[uid] = {"mode": "add_pending", "name": name, "url": url, "err": err or f"HTTP {code}"}
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(types.InlineKeyboardButton("➕ Phir bhi Add karo", callback_data="add_force"),
               types.InlineKeyboardButton("❌ Cancel", callback_data="m_main"))
        bot.edit_message_text(
            f"❌ Abhi jawab nahi mila (<code>{esc(err or str(code))}</code>).\n\n"
            "Chaho to <b>Phir bhi Add karo</b> dabao (background me jagaata rahega), ya sahi URL bhejo.",
            m.chat.id, wait.message_id, parse_mode="HTML", reply_markup=kb,
        )
        return

    with lock:
        if any(t["url"] == url for t in data["targets"]):
            states.pop(uid, None)
            bot.edit_message_text("ℹ️ Yeh URL pehle se list me hai.", m.chat.id, wait.message_id)
            return
        tid = data["next_id"]
        data["next_id"] = tid + 1
        entry = new_target_entry(tid, name, url, ok_init=True, ms=ms, code=code or 200)
        entry["last_attempts"] = used
        data["targets"].append(entry)
    save_data()
    states.pop(uid, None)
    bot.edit_message_text(
        f"✅ <b>{esc(name)}</b> add ho gaya aur monitoring start!\n"
        f"⚡ Response: {ms} ms (attempts: {used})",
        m.chat.id, wait.message_id, parse_mode="HTML",
    )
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
    up, down, paused = counts()
    with lock:
        total = len(data["targets"])
    return jsonify(
        status="ok",
        uptime=int(time.time() - START_TIME),
        bots=total,
        online=up,
        down=down,
        paused=paused,
        pending=max(0, total - up - down - paused),
        self_ok=web.get("self_ok"),
    )


@flask_app.route("/status")
def status():
    if STATUS_KEY and request.args.get("key") != STATUS_KEY:
        return Response("Unauthorized", status=401)
    up, down, paused = counts()
    with lock:
        targets = [dict(t) for t in data["targets"]]
        interval = int(data["interval"])
    rows = ""
    for t in targets:
        cls = "p" if not t.get("active", True) else ("u" if t.get("up") else ("d" if t.get("up") is False else ""))
        ms = f"{t['last_ms']} ms" if t.get("last_ms") else "—"
        err = esc(t.get("last_err") or "") if t.get("up") is False else "OK"
        rows += (
            f"<tr class='{cls}'><td>{icon(t)} {esc(t['name'])}</td><td>{ms}</td><td>{avg_ms(t)}</td>"
            f"<td>{uptime_pct(t)}</td><td>{ago(t.get('last_check'))}</td><td>{ago(t.get('last_down'))}</td>"
            f"<td>{err}</td></tr>"
        )
    if not rows:
        rows = "<tr><td colspan=7>Koi bot add nahi hai</td></tr>"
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
<div class="b p">Paused<b>{paused}</b></div><div class="b">Interval<b>{interval // 60} min</b></div>
<div class="b">Self keep-alive<b style="font-size:14px">{esc(self_status())}</b></div></div>
<div class="w"><table><tr><th>BOT</th><th>LAST</th><th>AVG</th><th>UPTIME</th><th>CHECKED</th><th>LAST DOWN</th><th>INFO</th></tr>{rows}</table></div>
<div class="f">Monitor uptime: {fmt_dur(time.time() - START_TIME)} · Har 15 sec me refresh</div></body></html>"""
    return Response(page, mimetype="text/html")


def self_pinger():
    """Monitor bot khud na soye, isliye apne hi URL ko ping karta rehta hai."""
    if not PING_URL:
        logger.warning("self_pinger band: PING_URL / RENDER_EXTERNAL_URL set nahi hai!")
        return
    time.sleep(10)
    while True:
        ok = False
        last_err = ""
        for attempt in range(3):
            target_url = PING_URL + ("/health" if attempt < 2 else "/")
            try:
                r = requests.get(target_url, timeout=25, headers=BROWSER_HEADERS)
                if r.ok:
                    ok = True
                    last_err = ""
                    r.close()
                    break
                last_err = f"HTTP {r.status_code}"
                r.close()
            except Exception as e:
                last_err = str(e)[:80]
            time.sleep(8)
        web.update(self_ok=ok, self_at=time.time(), self_err=last_err)
        if not ok:
            logger.warning("self ping failed: %s", last_err)
        time.sleep(SELF_PING_INTERVAL)


def run_web():
    port = int(os.environ.get("PORT", 8000))
    while True:
        try:
            try:
                from waitress import serve
                logger.info("Web server starting with waitress on port %s", port)
                serve(flask_app, host="0.0.0.0", port=port, threads=8)
            except ImportError:
                logger.info("Web server starting with Flask on port %s", port)
                flask_app.run("0.0.0.0", port=port, threaded=True, use_reloader=False)
        except Exception as e:
            logger.error("web server error: %s", e)
            time.sleep(3)


def run_polling():
    while True:
        try:
            try:
                bot.remove_webhook(drop_pending_updates=False)
            except Exception as e:
                logger.warning("remove_webhook: %s", e)
            bot.get_me()
            bot.infinity_polling(timeout=25, long_polling_timeout=15)
        except Exception as e:
            logger.error("polling crashed, restarting in 5s: %s", e)
            time.sleep(5)


if __name__ == "__main__":
    logger.info("monitor starting...")
    seed_from_env()
    threading.Thread(target=run_web, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=self_pinger, daemon=True).start()
    run_polling()
