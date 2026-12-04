#!/usr/bin/env python3
"""
ARGON D35 cycle scanner (ALERTS ONLY) for Nifty 50 monthly options, using the Upstox API.

Modes:
  python argon_scanner.py scan      # default. Run every ~5 min during market hours
  python argon_scanner.py status    # print saved cycle state
"""
import csv
import html
import json
import math
import os
import re
import sys
from datetime import date, datetime, time as dtime, timedelta
from typing import NamedTuple, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

# ==============================================================================
# ACTUAL LIVE TRADE OVERRIDE (Auto-applies ONLY to matching cycle_key)
# Update these values whenever your actual executed strikes/prices differ from 10 AM model
# ==============================================================================
ACTUAL_TRADE_OVERRIDE = {
    "enabled": True,
    "cycle_key": "2026-12-29",
    "actual_anchor": 25650,          # Midpoint of 26400 CE & 24900 PE
    "legs": [
        {"side": "SELL", "opt": "CE", "strike": 26400, "expiry": "2026-12-29", "qty": 65, "avg_px": 143.35},
        {"side": "SELL", "opt": "PE", "strike": 24900, "expiry": "2026-12-29", "qty": 65, "avg_px": 124.55},
        {"side": "BUY",  "opt": "CE", "strike": 26900, "expiry": "2027-01-25", "qty": 65, "avg_px": 190.70},
        {"side": "BUY",  "opt": "PE", "strike": 24400, "expiry": "2027-01-25", "qty": 65, "avg_px": 129.35},
    ],
}

# ==============================================================================
# CONFIG
# ==============================================================================
IST = ZoneInfo("Asia/Kolkata")
BASE_URL = "https://api.upstox.com"
NIFTY_KEY = "NSE_INDEX|Nifty 50"
NIFTY_ENC = quote(NIFTY_KEY, safe="")

MARKET_OPEN = dtime(9, 15)
MARKET_CLOSE = dtime(15, 32)
HEARTBEAT_TIME = dtime(9, 30)
ANCHOR_TIME = dtime(10, 0)
EXTREMES_FROM = dtime(9, 20)
T1_ALERT_TIME = dtime(14, 45)
MAX_DATA_LAG_MIN = 5

CYCLE_OFFSET_DAYS = 27
W1_DAYS = 5
SELL_PCT = 3.0
WING_PCT = 5.0
W1_BREACH_PCT = 3.00
W2_BREACH_PCT = 3.75
CAL_PCT = 4.5
MIN_REDEPLOY_DAYS = 3

CYCLE_FILE = "argon_cycle.json"
CACHE_FILE = "argon_cache.json"
EVAL_FILE = "argon_eval_log.csv"

UPSTOX_TOKEN = os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip()
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
TG_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

HEADERS = {"Accept": "application/json", "Authorization": f"Bearer {UPSTOX_TOKEN}"}
DIVIDER = "────────────────────"


# ==============================================================================
# SMALL HELPERS
# ==============================================================================
class AuthError(Exception):
    """Upstox rejected the access token (expired or invalid)."""


class Bar(NamedTuple):
    ts: datetime
    o: float
    h: float
    l: float
    c: float


def log(msg: str) -> None:
    print(f"[{datetime.now(IST):%H:%M:%S}] {msg}", flush=True)


def fnum(x, default: float = 0.0) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def read_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"Could not read {path}: {type(e).__name__}")
        return default


def write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)
    os.replace(tmp, path)


def append_csv(path: str, fields: list, row: dict) -> None:
    exists = os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if not exists:
            w.writeheader()
        w.writerow(row)


def round_100(val: float) -> int:
    return int(math.floor(val / 100.0 + 0.5) * 100)


def cd(cycle: dict, key: str) -> Optional[date]:
    v = cycle.get(key)
    return date.fromisoformat(v) if v else None


def strip_html(text: str) -> str:
    clean = re.sub(r"<[^>]+>", "", text)
    return html.unescape(clean)


def has_active_override(cycle: dict) -> bool:
    return (
        ACTUAL_TRADE_OVERRIDE.get("enabled", False)
        and cycle.get("cycle_key") == ACTUAL_TRADE_OVERRIDE.get("cycle_key")
        and not cycle.get("is_w2_redeploy", False)
    )


def get_effective_anchor(cycle: dict) -> Optional[float]:
    if has_active_override(cycle) and ACTUAL_TRADE_OVERRIDE.get("actual_anchor"):
        return float(ACTUAL_TRADE_OVERRIDE["actual_anchor"])
    return float(cycle["anchor"]) if cycle.get("anchor") is not None else None


# ==============================================================================
# TRADING CALENDAR
# ==============================================================================
def is_trading_day(d: date, holidays: set) -> bool:
    return d.weekday() < 5 and d not in holidays


def prev_trading_day(d: date, holidays: set) -> date:
    cur = d - timedelta(days=1)
    while not is_trading_day(cur, holidays):
        cur -= timedelta(days=1)
    return cur


def next_trading_day(d: date, holidays: set) -> date:
    cur = d + timedelta(days=1)
    while not is_trading_day(cur, holidays):
        cur += timedelta(days=1)
    return cur


def next_or_same_trading_day(d: date, holidays: set) -> date:
    cur = d
    while not is_trading_day(cur, holidays):
        cur += timedelta(days=1)
    return cur


def trading_days_between(a: date, b: date, holidays: set) -> list:
    out, cur = [], a
    while cur <= b:
        if is_trading_day(cur, holidays):
            out.append(cur)
        cur += timedelta(days=1)
    return out


def trading_day_index(start: date, d: date, holidays: set) -> int:
    return len(trading_days_between(start, d, holidays))


def week2_start_day(cycle_start: date, holidays: set) -> date:
    cur = cycle_start
    for _ in range(W1_DAYS):
        cur = next_trading_day(cur, holidays)
    return cur


# ==============================================================================
# NOTIFICATIONS
# ==============================================================================
def send_telegram(html_message: str) -> bool:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": TG_CHAT_ID,
                "text": html_message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        log(f"Telegram status={r.status_code}")
        return r.status_code == 200
    except Exception as e:
        log(f"Telegram error: {type(e).__name__}")
        return False


def send_ntfy(title: str, plain_message: str, priority: str, tags: str) -> bool:
    try:
        r = requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=plain_message.encode("utf-8"),
            headers={"Title": title, "Priority": priority, "Tags": tags},
            timeout=15,
        )
        log(f"ntfy status={r.status_code}")
        return r.status_code in (200, 201, 202)
    except Exception as e:
        log(f"ntfy error: {type(e).__name__}")
        return False


def notify(ntfy_title: str, html_message: str, priority: str = "high", tags: str = "shield") -> bool:
    plain = strip_html(html_message)
    ntfy_ok = send_ntfy(ntfy_title, plain, priority, tags)
    tg_ok = send_telegram(html_message)
    return ntfy_ok or tg_ok


def send_once(store: dict, path: str, key: str, html_message: str,
              priority: str = "high", tags: str = "shield", ntfy_title: str = "ARGON D35") -> bool:
    if key in store["sent"]:
        return False
    if notify(ntfy_title, html_message, priority, tags):
        store["sent"].append(key)
        write_json(path, store)
        return True
    log(f"Delivery failed for {key}; will retry on the next run")
    return False


# ==============================================================================
# UPSTOX API & LIVE MTM VALUATION
# ==============================================================================
def api_get(path: str, params: Optional[dict] = None, timeout: int = 20) -> Optional[dict]:
    try:
        r = requests.get(BASE_URL + path, headers=HEADERS, params=params, timeout=timeout)
    except requests.RequestException as e:
        log(f"HTTP error on {path}: {type(e).__name__}")
        return None
    if r.status_code in (401, 403):
        raise AuthError(f"Upstox auth failed (HTTP {r.status_code}) on {path}")
    if r.status_code != 200:
        log(f"{path} -> HTTP {r.status_code}: {r.text[:200]}")
        return None
    try:
        return r.json()
    except ValueError:
        log(f"{path} -> invalid JSON")
        return None


def parse_candles(raw) -> list:
    bars = []
    for c in raw or []:
        try:
            ts = datetime.fromisoformat(c[0]).astimezone(IST)
            bars.append(Bar(ts, float(c[1]), float(c[2]), float(c[3]), float(c[4])))
        except (ValueError, TypeError, IndexError):
            continue
    bars.sort(key=lambda b: b.ts)
    return bars


def fetch_day_bars(d: date, today: date) -> list:
    if d == today:
        path = f"/v3/historical-candle/intraday/{NIFTY_ENC}/minutes/1"
    else:
        ds = d.isoformat()
        path = f"/v3/historical-candle/{NIFTY_ENC}/minutes/1/{ds}/{ds}"
    js = api_get(path)
    bars = parse_candles((js or {}).get("data", {}).get("candles", []))
    return [b for b in bars if b.ts.date() == d]


def fetch_live_mtm(legs: list) -> Optional[dict]:
    """Fetches current LTPs from Upstox option chains and computes live MTM P&L."""
    expiries = sorted({leg["expiry"] for leg in legs})
    ltp_map = {}
    for exp in expiries:
        js = api_get("/v2/option/chain", params={"instrument_key": NIFTY_KEY, "expiry_date": exp}, timeout=15)
        for row in (js or {}).get("data", []) or []:
            stk = int(round(fnum(row.get("strike_price"))))
            ce_ltp = fnum((row.get("call_options") or {}).get("market_data", {}).get("ltp"))
            pe_ltp = fnum((row.get("put_options") or {}).get("market_data", {}).get("ltp"))
            if ce_ltp > 0:
                ltp_map[(exp, stk, "CE")] = ce_ltp
            if pe_ltp > 0:
                ltp_map[(exp, stk, "PE")] = pe_ltp

    total_pnl = 0.0
    priced_legs = []
    for leg in legs:
        ltp = ltp_map.get((leg["expiry"], leg["strike"], leg["opt"]))
        if ltp is None:
            return None
        diff = (ltp - leg["avg_px"]) if leg["side"] == "BUY" else (leg["avg_px"] - ltp)
        leg_pnl = diff * leg["qty"]
        total_pnl += leg_pnl
        priced_legs.append({**leg, "ltp": ltp, "pnl": leg_pnl})
    return {"total_pnl": total_pnl, "legs": priced_legs}


def get_nse_holidays() -> Optional[set]:
    js = api_get("/v2/market/holidays", timeout=15)
    if js is None:
        return None
    holidays = set()
    for item in js.get("data", []):
        closed = item.get("closed_exchanges") or []
        if "NSE" in closed or "NFO" in closed:
            try:
                holidays.add(date.fromisoformat(item["date"]))
            except (ValueError, KeyError, TypeError):
                pass
    return holidays


def get_active_monthly_expiries(today: date, holidays: set) -> Optional[tuple]:
    js = api_get("/v2/option/contract", params={"instrument_key": NIFTY_KEY})
    if not js:
        return None
    all_exp, monthly = set(), set()
    for c in js.get("data", []):
        try:
            e = date.fromisoformat(c["expiry"])
        except (KeyError, ValueError, TypeError):
            continue
        if e < today:
            continue
        all_exp.add(e)
        if c.get("weekly") is False:
            monthly.add(e)
    if monthly:
        monthly_list = sorted(monthly)
    else:
        by_ym = {}
        for e in sorted(all_exp):
            by_ym[(e.year, e.month)] = e
        monthly_list = sorted(by_ym.values())
    for i, m in enumerate(monthly_list):
        if today <= prev_trading_day(m, holidays):
            return (m, monthly_list[i + 1]) if i + 1 < len(monthly_list) else None
    return None


# ==============================================================================
# CACHE & CYCLE STATE
# ==============================================================================
def load_cache(today: date) -> dict:
    data = read_json(CACHE_FILE, {})
    if isinstance(data, dict) and data.get("date") == today.isoformat():
        data.setdefault("sent", [])
        data.setdefault("holidays", None)
        data.setdefault("expiries", None)
        return data
    return {"date": today.isoformat(), "sent": [], "holidays": None, "expiries": None}


def save_cache(cache: dict) -> None:
    write_json(CACHE_FILE, cache)


def new_cycle(cur_monthly: date, next_monthly: date, holidays: set) -> dict:
    t1 = prev_trading_day(cur_monthly, holidays)
    start = next_or_same_trading_day(cur_monthly - timedelta(days=CYCLE_OFFSET_DAYS), holidays)
    return {
        "cycle_key": cur_monthly.isoformat(),
        "cur_monthly": cur_monthly.isoformat(),
        "next_monthly": next_monthly.isoformat(),
        "t1_exit": t1.isoformat(),
        "cycle_start": start.isoformat(),
        "phase": "AWAIT_ANCHOR",
        "start_day": start.isoformat(),
        "anchor": None,
        "raw_anchor": None,
        "is_w2_redeploy": False,
        "redeploys": 0,
        "breach_day": None,
        "checked_through": None,
        "sent": [],
    }


def save_cycle(cycle: dict) -> None:
    write_json(CYCLE_FILE, cycle)


def cycle_id(cycle: dict) -> str:
    return f"{cycle['cycle_key']}#{cycle['redeploys']}"


class Ctx:
    def __init__(self, now: datetime, holidays: set, cache: dict):
        self.now = now
        self.today = now.date()
        self.t = now.time()
        self.holidays = holidays
        self.cache = cache
        self._bars = {}

    def day_bars(self, d: date) -> list:
        if d not in self._bars:
            self._bars[d] = fetch_day_bars(d, self.today)
        return self._bars[d]

    def system_alert(self, key: str, message: str) -> None:
        send_once(self.cache, CACHE_FILE, key, message, priority="high", tags="warning")


# ==============================================================================
# LEVELS AND STYLED TELEGRAM CARDS
# ==============================================================================
def levels(anchor: float, cycle: dict) -> dict:
    base = {
        "ce_sell": round_100(anchor * (1 + SELL_PCT / 100)),
        "pe_sell": round_100(anchor * (1 - SELL_PCT / 100)),
        "ce_buy": round_100(anchor * (1 + WING_PCT / 100)),
        "pe_buy": round_100(anchor * (1 - WING_PCT / 100)),
        "trig_up": round_100(anchor * (1 + W2_BREACH_PCT / 100)),
        "trig_dn": round_100(anchor * (1 - W2_BREACH_PCT / 100)),
        "cal_up": round_100(anchor * (1 + CAL_PCT / 100)),
        "cal_dn": round_100(anchor * (1 - CAL_PCT / 100)),
    }
    if has_active_override(cycle):
        for leg in ACTUAL_TRADE_OVERRIDE["legs"]:
            if leg["side"] == "SELL" and leg["opt"] == "CE":
                base["ce_sell"] = leg["strike"]
            elif leg["side"] == "SELL" and leg["opt"] == "PE":
                base["pe_sell"] = leg["strike"]
            elif leg["side"] == "BUY" and leg["opt"] == "CE":
                base["ce_buy"] = leg["strike"]
            elif leg["side"] == "BUY" and leg["opt"] == "PE":
                base["pe_buy"] = leg["strike"]
    return base


def fmt_d(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%d %b %Y")


def fmt_dm(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%d %b").upper()


def build_textbook(cycle: dict, spot: Optional[float], day_num: int, holidays: set) -> str:
    a = get_effective_anchor(cycle)
    L = levels(a, cycle)
    cur_dm, nxt_dm = fmt_dm(cycle["cur_monthly"]), fmt_dm(cycle["next_monthly"])
    redeploy = cycle["is_w2_redeploy"]
    header = (
        "🔄 <b>ARGON D35 | WEEK-2 REDEPLOY TEXTBOOK</b>"
        if redeploy
        else "🔷 <b>ARGON D35 | ENTRY TEXTBOOK</b>"
    )
    start_str = fmt_d(cycle["start_day"]).upper()
    move_txt = f" (<code>{(spot - a) / a * 100:+.2f}%</code>)" if spot else ""
    w2_day = week2_start_day(cd(cycle, "cycle_start"), holidays)

    lines = [header]
    if day_num > 1:
        lines.append(f"⏳ <i>Catch-up alert on Day {day_num} (anchored from {start_str})</i>")

    lines.extend([
        f"📅 <code>{start_str}</code> · <b>DAY {day_num} / 28</b>",
        DIVIDER,
        "📊 <b>MARKET ANCHOR</b>",
    ])
    if spot:
        lines.append(f"• <b>Live Spot:</b> <code>{spot:,.2f}</code>{move_txt}")
    lines.extend([
        f"• <b>10 AM Spot:</b> <code>{cycle['raw_anchor']:,.2f}</code>",
        f"• <b>Active Anchor:</b> <b><code>{a:,.0f}</code></b> 🔒",
        "",
        "📌 <b>ENTRY LEGS (DIAGONAL)</b>",
        f"🔴 <b>SELL {SELL_PCT:.1f}% | <code>{cur_dm}</code></b>",
        f"   • <code>{L['ce_sell']:,} CE</code>",
        f"   • <code>{L['pe_sell']:,} PE</code>",
        "",
        f"🟢 <b>BUY {WING_PCT:.1f}% | <code>{nxt_dm}</code></b>",
        f"   • <code>{L['ce_buy']:,} CE</code>",
        f"   • <code>{L['pe_buy']:,} PE</code>",
        "",
    ])

    if not redeploy:
        lines.extend([
            f"⚠️ <b>WEEK 1 | MANDATORY EXIT (<code>{W1_BREACH_PCT:.2f}%</code>)</b>",
            f"🔺 Upper: <b><code>{a * (1 + W1_BREACH_PCT / 100):,.1f}</code></b> (<code>{L['ce_sell']:,} CE</code>)",
            f"🔻 Lower: <b><code>{a * (1 - W1_BREACH_PCT / 100):,.1f}</code></b> (<code>{L['pe_sell']:,} PE</code>)",
            f"👉 <i>Days 1–{W1_DAYS}: Touch either level → EXIT ALL 4 LEGS, stay flat through Week 1, &amp; redeploy Week 2 on <b><code>{fmt_d(w2_day.isoformat())}</code></b> at 10:00 AM.</i>",
            "",
            f"🔄 <b>WEEK 2–4 | ADJUSTMENT (<code>{W2_BREACH_PCT:.2f}%</code>)</b>",
        ])
    else:
        lines.append(f"🔄 <b>WEEK 2–4 | ADJUSTMENT (<code>{W2_BREACH_PCT:.2f}%</code>)</b>")

    lines.extend([
        f"🔺 Upper: <b><code>{a * (1 + W2_BREACH_PCT / 100):,.1f}</code></b> | 🔻 Lower: <b><code>{a * (1 - W2_BREACH_PCT / 100):,.1f}</code></b>",
        f"👉 <i>On touch → Adjust <code>{SELL_PCT:.1f}%</code> leg &amp; start <b><code>{CAL_PCT:.2f}%</code> True Calendar</b>:</i>",
        f"   • Upside: <b><code>{L['cal_up']:,} CE</code></b> (<code>{cur_dm}</code> / <code>{nxt_dm}</code>)",
        f"   • Downside: <b><code>{L['cal_dn']:,} PE</code></b> (<code>{cur_dm}</code> / <code>{nxt_dm}</code>)",
        "",
        "🗓️ <b>CYCLE DATES</b>",
        f"• <b>T-1 Exit:</b> <code>{fmt_d(cycle['t1_exit'])}</code> (<code>15:15 IST</code>)",
        f"• <b>Sell Expiry:</b> <code>{fmt_d(cycle['cur_monthly'])}</code>",
        f"• <b>Buy Expiry:</b> <code>{fmt_d(cycle['next_monthly'])}</code>",
    ])
    return "\n".join(lines)


def send_morning_heartbeat(cycle: dict, ctx: Ctx) -> None:
    """Sends a 1-per-day 09:30 AM IST status card showing % from anchor, breach distance & live MTM."""
    if ctx.t < HEARTBEAT_TIME:
        return
    hb_key = f"HEARTBEAT_{ctx.today.isoformat()}"
    if hb_key in ctx.cache["sent"]:
        return

    phase = cycle["phase"]
    today_str = fmt_d(ctx.today.isoformat()).upper()
    cycle_day = trading_day_index(cd(cycle, "cycle_start"), ctx.today, ctx.holidays)

    if phase == "DONE":
        return

    if phase == "REDEPLOY_PENDING":
        w2_day = week2_start_day(cd(cycle, "cycle_start"), ctx.holidays)
        msg = (
            f"☀️ <b>ARGON D35 | MORNING HEARTBEAT</b>\n"
            f"📅 <code>{today_str}</code> · <b>DAY {cycle_day} / 28</b>\n"
            f"{DIVIDER}\n"
            f"⏸️ <b>STATUS:</b> <b>FLAT (WEEK-1 COOL-OFF)</b>\n"
            f"• Week-1 breached on <code>{fmt_d(cycle['breach_day'])}</code>.\n"
            f"• Fresh Week-2 Textbook deploys on <b><code>{fmt_d(w2_day.isoformat())}</code></b> at <code>10:00 AM</code>."
        )
        send_once(ctx.cache, CACHE_FILE, hb_key, msg, priority="low", tags="sunny")
        return

    a = get_effective_anchor(cycle)
    if phase != "ACTIVE" or a is None:
        return

    if ctx.today == cd(cycle, "start_day"):
        return

    bars = ctx.day_bars(ctx.today)
    if not bars:
        return
    spot = bars[-1].c
    L = levels(a, cycle)
    cur_dm, nxt_dm = fmt_dm(cycle["cur_monthly"]), fmt_dm(cycle["next_monthly"])

    struct_day = trading_day_index(cd(cycle, "start_day"), ctx.today, ctx.holidays)
    is_w1 = (not cycle["is_w2_redeploy"]) and (struct_day <= W1_DAYS)
    breach_pct = W1_BREACH_PCT if is_w1 else W2_BREACH_PCT
    rule_badge = f"W1 EXIT ±{breach_pct:.2f}%" if is_w1 else f"W2–W4 ADJ ±{breach_pct:.2f}%"

    up_lvl = a * (1.0 + breach_pct / 100.0)
    dn_lvl = a * (1.0 - breach_pct / 100.0)
    w2_up = a * (1.0 + W2_BREACH_PCT / 100.0)
    w2_dn = a * (1.0 - W2_BREACH_PCT / 100.0)

    move_pct = (spot - a) / a * 100.0
    up_rem_pts = up_lvl - spot
    up_rem_pct = (up_rem_pts / a) * 100.0
    dn_rem_pts = spot - dn_lvl
    dn_rem_pct = (dn_rem_pts / a) * 100.0

    up_status = "🚨 BREACHED" if up_rem_pts <= 0 else f"<code>{up_rem_pts:,.1f} pts</code> (<code>{up_rem_pct:.2f}%</code>) away"
    dn_status = "🚨 BREACHED" if dn_rem_pts <= 0 else f"<code>{dn_rem_pts:,.1f} pts</code> (<code>{dn_rem_pct:.2f}%</code>) away"

    lines = [
        f"☀️ <b>ARGON D35 | MORNING HEARTBEAT</b>",
        f"📅 <code>{today_str}</code> · <b>DAY {cycle_day} / 28</b> (<code>{rule_badge}</code>)",
        DIVIDER,
        f"📊 <b>SPOT &amp; DISTANCE FROM ANCHOR</b>",
        f"• <b>Live Spot:</b> <code>{spot:,.2f}</code> (<b><code>{move_pct:+.2f}%</code></b> from Anchor)",
        f"• <b>Active Anchor:</b> <b><code>{a:,.0f}</code></b> 🔒",
        "",
        f"🎯 <b>ACTIVE BREACH PROXIMITY (<code>±{breach_pct:.2f}%</code>)</b>",
        f"🔺 <b>Upper (<code>{up_lvl:,.1f}</code>):</b> {up_status}",
        f"🔻 <b>Lower (<code>{dn_lvl:,.1f}</code>):</b> {dn_status}",
    ]

    if is_w1:
        lines.extend([
            f"🔄 <i>W2–W4 3.75% Roadmap: <code>{w2_up:,.1f}</code> (<code>{L['cal_up']:,} CE</code>) | <code>{w2_dn:,.1f}</code> (<code>{L['cal_dn']:,} PE</code>)</i>",
        ])

    lines.extend([
        "",
        f"📌 <b>LIVE POSITIONS ({'ACTUAL EXECUTED' if has_active_override(cycle) else 'MODEL'})</b>",
        f"🔴 <b>SELL:</b> <code>{L['ce_sell']:,} CE</code> &amp; <code>{L['pe_sell']:,} PE</code> (<code>{cur_dm}</code>)",
        f"🟢 <b>BUY:</b>  <code>{L['ce_buy']:,} CE</code> &amp; <code>{L['pe_buy']:,} PE</code> (<code>{nxt_dm}</code>)",
    ])

    if has_active_override(cycle):
        mtm = fetch_live_mtm(ACTUAL_TRADE_OVERRIDE["legs"])
        if mtm is not None:
            tot = mtm["total_pnl"]
            icon = "🟢" if tot >= 0 else "🔴"
            lines.append(f"💰 <b>Live MTM P&amp;L:</b> {icon} <b><code>₹{tot:+,.2f}</code></b>")
            for lg in mtm["legs"]:
                lines.append(
                    f"   • <code>{lg['strike']:,} {lg['opt']}</code>: Avg <code>₹{lg['avg_px']:.2f}</code> → <code>₹{lg['ltp']:.2f}</code> (<code>₹{lg['pnl']:+,.0f}</code>)"
                )

    lines.append(f"🗓️ <b>T-1 Exit:</b> <code>{fmt_d(cycle['t1_exit'])}</code> (<code>15:15 IST</code>)")
    send_once(ctx.cache, CACHE_FILE, hb_key, "\n".join(lines), priority="low", tags="sunny")


# ==============================================================================
# CYCLE ENGINE
# ==============================================================================
def anchor_price_from_bars(bars: list, allow_fallback: bool) -> Optional[float]:
    for b in bars:
        if b.ts.time() == ANCHOR_TIME:
            return b.o
    if allow_fallback:
        prior = [b for b in bars if dtime(9, 55) <= b.ts.time() < ANCHOR_TIME]
        if prior:
            return prior[-1].c
    return None


def lock_anchor(cycle: dict, ctx: Ctx) -> bool:
    sd = cd(cycle, "start_day")
    if sd > ctx.today:
        log(f"Waiting for structure start day {sd}.")
        return False
    if sd == ctx.today and ctx.t < ANCHOR_TIME:
        log("Waiting for the 10:00 IST bar to anchor.")
        return False
    bars = ctx.day_bars(sd)
    just_after_open = (sd == ctx.today and ctx.t < dtime(10, 1))
    px = anchor_price_from_bars(bars, allow_fallback=not just_after_open)
    if px is None:
        if just_after_open:
            log("10:00 bar not available yet; waiting.")
        else:
            log(f"No usable 10:00 price for {sd}.")
            ctx.system_alert(
                f"GAP_ANCHOR_{sd}",
                f"⚠️ <b>ARGON D35 | DATA GAP</b>\nNo 10:00 AM bar found for <code>{fmt_d(sd.isoformat())}</code>. Retrying.",
            )
        return False
    cycle["raw_anchor"] = round(px, 2)
    cycle["anchor"] = round_100(px)
    cycle["phase"] = "ACTIVE"
    cycle["checked_through"] = prev_trading_day(sd, ctx.holidays).isoformat()
    save_cycle(cycle)
    log(f"Anchor locked: raw {px:.2f} -> {cycle['anchor']} (start day {sd})")
    return True


def start_redeploy(cycle: dict, ctx: Ctx) -> bool:
    bd = cd(cycle, "breach_day")
    first = week2_start_day(cd(cycle, "cycle_start"), ctx.holidays)
    if ctx.today < first:
        return False
    t1 = cd(cycle, "t1_exit")
    remaining = len(trading_days_between(first, t1, ctx.holidays))
    if remaining < MIN_REDEPLOY_DAYS:
        key = f"NO_REDEPLOY_{cycle_id(cycle)}"
        msg = (
            f"🛑 <b>ARGON D35 | NO REDEPLOY</b>\n"
            f"{DIVIDER}\n"
            f"Week-1 breach occurred on <code>{fmt_d(bd.isoformat())}</code>, leaving only "
            f"<b>{remaining} trading day(s)</b> after Week-1 expiry before T-1 exit (<code>{fmt_d(cycle['t1_exit'])}</code>).\n"
            f"👉 <i>Cycle complete — stay flat until next monthly cycle.</i>"
        )
        send_once(cycle, CYCLE_FILE, key, msg, priority="high", tags="stop_sign")
        cycle["phase"] = "DONE"
        save_cycle(cycle)
        return False
    cycle["redeploys"] += 1
    cycle["is_w2_redeploy"] = True
    cycle["start_day"] = first.isoformat()
    cycle["anchor"] = None
    cycle["raw_anchor"] = None
    cycle["phase"] = "AWAIT_ANCHOR"
    cycle["checked_through"] = prev_trading_day(first, ctx.holidays).isoformat()
    save_cycle(cycle)
    log(f"Redeploy structure #{cycle['redeploys']} starts on Week-2 Day 1: {first}")
    return True


def day_extremes(cycle: dict, d: date, bars: list) -> Optional[tuple]:
    from_t = EXTREMES_FROM
    if d == cd(cycle, "start_day"):
        from_t = max(from_t, ANCHOR_TIME)
    sel = [b for b in bars if b.ts.time() >= from_t]
    if not sel:
        return None
    return max(b.h for b in sel), min(b.l for b in sel)


def apply_rules(cycle: dict, d: date, ext: tuple, ctx: Ctx, spot: Optional[float], late: bool) -> str:
    anchor = get_effective_anchor(cycle)
    hi, lo = ext
    up = (hi - anchor) / anchor * 100.0
    dn = (anchor - lo) / anchor * 100.0
    start = cd(cycle, "start_day")
    cid = cycle_id(cycle)
    day_num = trading_day_index(start, d, ctx.holidays)
    is_w1 = (not cycle["is_w2_redeploy"]) and day_num <= W1_DAYS
    late_tag = f"⏳ <i>Replay of {fmt_d(d.isoformat())}</i>\n" if late else ""
    spot_line = f"• <b>Live Spot:</b> <code>{spot:,.2f}</code>\n" if spot else ""
    L = levels(anchor, cycle)
    cur_dm, nxt_dm = fmt_dm(cycle["cur_monthly"]), fmt_dm(cycle["next_monthly"])

    mtm_line = ""
    if has_active_override(cycle) and not late:
        mtm = fetch_live_mtm(ACTUAL_TRADE_OVERRIDE["legs"])
        if mtm is not None:
            tot = mtm["total_pnl"]
            icon = "🟢" if tot >= 0 else "🔴"
            mtm_line = f"• <b>Live MTM P&amp;L:</b> {icon} <b><code>₹{tot:+,.2f}</code></b>\n"

    if is_w1:
        if max(up, dn) >= W1_BREACH_PCT:
            side = "UPSIDE" if up >= dn else "DOWNSIDE"
            arrow = "🔺" if side == "UPSIDE" else "🔻"
            leg = f"{L['ce_sell']:,} CE" if side == "UPSIDE" else f"{L['pe_sell']:,} PE"
            redeploy_day = week2_start_day(cd(cycle, "cycle_start"), ctx.holidays)
            msg = (
                f"🚨 <b>ARGON D35 | WEEK-1 MANDATORY EXIT!</b>\n"
                f"{late_tag}"
                f"📅 <code>{fmt_d(d.isoformat()).upper()}</code> · <b>DAY {day_num}</b>\n"
                f"{DIVIDER}\n"
                f"{spot_line}"
                f"{mtm_line}"
                f"• <b>Day High / Low:</b> <code>{hi:,.1f}</code> (<code>{up:+.2f}%</code>) / <code>{lo:,.1f}</code> (<code>{-dn:+.2f}%</code>)\n"
                f"• <b>Active Anchor:</b> <code>{anchor:,.0f}</code>\n"
                f"• <b>Breach Side:</b> {arrow} <b>{side}</b> (Short <code>{leg}</code>)\n"
                f"{DIVIDER}\n"
                f"👉 <b>ACTION:</b> Square off all 4 Argon legs immediately.\n"
                f"⏸️ Stay flat through Week-1 expiry; fresh Week-2 Textbook arrives at <code>10:00 AM</code> on <b><code>{fmt_d(redeploy_day.isoformat())}</code></b>."
            )
            key = f"W1_EXIT_{cid}"
            send_once(cycle, CYCLE_FILE, key, msg, priority="urgent", tags="rotating_light")
            if key not in cycle["sent"]:
                return "RETRY"
            cycle["phase"] = "REDEPLOY_PENDING"
            cycle["breach_day"] = d.isoformat()
            save_cycle(cycle)
            return "BREACH"
        return "OK"

    for side, pct, trig_stk, cal_stk, opt in (
        ("UP", up, L["trig_up"], L["cal_up"], "CE"),
        ("DN", dn, L["trig_dn"], L["cal_dn"], "PE"),
    ):
        if pct >= W2_BREACH_PCT:
            breached_stk = L["ce_sell"] if opt == "CE" else L["pe_sell"]
            extreme = hi if side == "UP" else lo
            arrow = "🔺 UPSIDE" if side == "UP" else "🔻 DOWNSIDE"
            msg = (
                f"⚡ <b>ARGON D35 | {W2_BREACH_PCT:.2f}% BREACH — ADJUST NOW!</b>\n"
                f"{late_tag}"
                f"📅 <code>{fmt_d(d.isoformat()).upper()}</code> · <b>DAY {day_num}</b>\n"
                f"{DIVIDER}\n"
                f"{spot_line}"
                f"{mtm_line}"
                f"• <b>Breach Extreme:</b> <code>{extreme:,.1f}</code> (<code>{pct:+.2f}%</code> vs Anchor <code>{anchor:,.0f}</code>)\n"
                f"• <b>Direction:</b> {arrow}\n"
                f"{DIVIDER}\n"
                f"1️⃣ <b>Adjust Breached {SELL_PCT:.1f}% Leg:</b>\n"
                f"   • Close / Roll <code>{breached_stk:,} {opt}</code> (<code>{cur_dm}</code>)\n\n"
                f"2️⃣ <b>Initiate Fresh {CAL_PCT:.2f}% True Calendar:</b>\n"
                f"   🔴 <b>SELL:</b> <code>{cal_stk:,} {opt}</code> (<code>{cur_dm}</code>)\n"
                f"   🟢 <b>BUY:</b>  <code>{cal_stk:,} {opt}</code> (<code>{nxt_dm}</code>)"
            )
            send_once(cycle, CYCLE_FILE, f"CAL45_{side}_{cid}", msg, priority="urgent", tags="shield")
    return "OK"


def ensure_textbook(cycle: dict, ctx: Ctx) -> None:
    key = f"TEXTBOOK_{cycle_id(cycle)}"
    if key in cycle["sent"]:
        return
    today_bars = ctx.day_bars(ctx.today)
    spot = today_bars[-1].c if today_bars else None
    day_num = trading_day_index(cd(cycle, "start_day"), ctx.today, ctx.holidays)
    send_once(cycle, CYCLE_FILE, key, build_textbook(cycle, spot, day_num, ctx.holidays), priority="high", tags="book")


def replay_past_days(cycle: dict, ctx: Ctx) -> str:
    ct = cd(cycle, "checked_through")
    days = trading_days_between(ct + timedelta(days=1), ctx.today - timedelta(days=1), ctx.holidays)
    for d in days:
        bars = ctx.day_bars(d)
        if not bars:
            log(f"No candles for {d}; cannot evaluate that day yet.")
            ctx.system_alert(
                f"GAP_DAY_{d}",
                f"⚠️ <b>ARGON D35 | DATA GAP</b>\nNo 1-minute candles for <code>{fmt_d(d.isoformat())}</code>. Replay paused.",
            )
            return "STOP"
        ext = day_extremes(cycle, d, bars)
        if ext is not None:
            res = apply_rules(cycle, d, ext, ctx, spot=None, late=True)
            if res == "RETRY":
                return "STOP"
            if res == "BREACH":
                cycle["checked_through"] = d.isoformat()
                save_cycle(cycle)
                return "BREACH"
        cycle["checked_through"] = d.isoformat()
        save_cycle(cycle)
    return "OK"


EVAL_FIELDS = ["ts", "cycle_id", "phase", "rule", "day_num", "spot", "anchor",
               "day_high_pct", "day_low_pct", "result"]


def live_check(cycle: dict, ctx: Ctx) -> None:
    bars = ctx.day_bars(ctx.today)
    if not bars:
        log("No intraday candles for today.")
        return
    lag_min = (ctx.now - bars[-1].ts).total_seconds() / 60.0
    if lag_min > MAX_DATA_LAG_MIN + 1:
        log(f"Newest bar is {lag_min:.0f} min old; skipping live check.")
        return
    spot = bars[-1].c
    anchor = get_effective_anchor(cycle)
    start = cd(cycle, "start_day")
    day_num = trading_day_index(start, ctx.today, ctx.holidays)
    rule = "W1" if (not cycle["is_w2_redeploy"] and day_num <= W1_DAYS) else "W2+"
    ext = day_extremes(cycle, ctx.today, bars)
    row = {"ts": ctx.now.isoformat(timespec="seconds"), "cycle_id": cycle_id(cycle),
           "phase": cycle["phase"], "rule": rule, "day_num": day_num,
           "spot": round(spot, 2), "anchor": anchor}
    if ext is None:
        row["result"] = "NO_EXTREMES_YET"
        append_csv(EVAL_FILE, EVAL_FIELDS, row)
        return
    hi, lo = ext
    row["day_high_pct"] = round((hi - anchor) / anchor * 100.0, 2)
    row["day_low_pct"] = round((lo - anchor) / anchor * 100.0, 2)
    row["result"] = apply_rules(cycle, ctx.today, ext, ctx, spot=spot, late=False)
    append_csv(EVAL_FILE, EVAL_FIELDS, row)
    log(f"{rule} day {day_num} | spot {spot:.1f} anchor {anchor:.0f} | "
        f"high {row['day_high_pct']:+.2f}% low {row['day_low_pct']:+.2f}% | {row['result']}")


def advance(cycle: dict, ctx: Ctx) -> None:
    for _ in range(12):
        phase = cycle["phase"]
        if phase == "DONE":
            log("Cycle finished (no redeploy). Nothing to do.")
            return
        if phase == "REDEPLOY_PENDING":
            if not start_redeploy(cycle, ctx):
                log("Redeploy pending until Week-2 start day.")
                return
            continue
        if phase == "AWAIT_ANCHOR":
            if not lock_anchor(cycle, ctx):
                return
            continue
        if phase == "ACTIVE":
            ensure_textbook(cycle, ctx)
            status = replay_past_days(cycle, ctx)
            if status == "BREACH":
                continue
            if status == "STOP":
                return
            live_check(cycle, ctx)
            return
    log("State machine step cap reached.")


# ==============================================================================
# MAIN
# ==============================================================================
def run_scan() -> None:
    now = datetime.now(IST)
    today = now.date()
    log(f"ARGON D35 scan at {now:%Y-%m-%d %H:%M:%S} IST")

    if today.weekday() >= 5:
        log("Weekend.")
        return
    if not (MARKET_OPEN <= now.time() <= MARKET_CLOSE):
        log("Outside market hours.")
        return

    cache = load_cache(today)
    if cache["holidays"] is None:
        hol = get_nse_holidays()
        if hol is None:
            log("Holiday list unavailable; assuming no holidays this run.")
            holidays = set()
        else:
            holidays = hol
            cache["holidays"] = sorted(d.isoformat() for d in hol)
            save_cache(cache)
    else:
        holidays = {date.fromisoformat(s) for s in cache["holidays"]}
    if today in holidays:
        log("Exchange holiday.")
        return

    ctx = Ctx(now, holidays, cache)

    if cache["expiries"] is None:
        exp = get_active_monthly_expiries(today, holidays)
        if exp is None:
            ctx.system_alert(
                "GAP_EXPIRY",
                "⚠️ <b>ARGON D35 | EXPIRY DATA GAP</b>\nCould not fetch current/next monthly Nifty expiries.",
            )
            return
        cache["expiries"] = [exp[0].isoformat(), exp[1].isoformat()]
        save_cache(cache)
    cur_monthly = date.fromisoformat(cache["expiries"][0])
    next_monthly = date.fromisoformat(cache["expiries"][1])

    cycle = read_json(CYCLE_FILE, None)
    if not isinstance(cycle, dict) or cycle.get("cycle_key") != cur_monthly.isoformat():
        cycle = new_cycle(cur_monthly, next_monthly, holidays)
        save_cycle(cycle)
        log(f"New cycle {cycle['cycle_key']}: start {cycle['cycle_start']}, T-1 exit {cycle['t1_exit']}")

    if today < cd(cycle, "cycle_start"):
        log(f"Waiting for cycle start {cycle['cycle_start']} (expiry {cycle['cur_monthly']}).")
        return

    advance(cycle, ctx)
    send_morning_heartbeat(cycle, ctx)

    if (cycle["phase"] == "ACTIVE" and today == cd(cycle, "t1_exit") and ctx.t >= T1_ALERT_TIME):
        msg = (
            f"⏰ <b>ARGON D35 | MANDATORY T-1 EXIT TODAY</b>\n"
            f"📅 <code>{fmt_d(cycle['t1_exit']).upper()}</code>\n"
            f"{DIVIDER}\n"
            f"Monthly expiry is tomorrow (<code>{fmt_d(cycle['cur_monthly'])}</code>).\n"
            f"👉 <b>ACTION:</b> Square off all open Argon and Calendar legs between <code>15:10 – 15:25 IST</code>."
        )
        send_once(cycle, CYCLE_FILE, f"T1_EXIT_{cycle['cycle_key']}", msg,
                  priority="urgent", tags="alarm_clock")


def main() -> int:
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else "scan"
    if mode == "status":
        print(json.dumps(read_json(CYCLE_FILE, {}), indent=2))
        return 0
    if mode != "scan":
        print(f"Unknown mode '{mode}'. Use 'scan' or 'status'.", file=sys.stderr)
        return 1
    if not UPSTOX_TOKEN or not NTFY_TOPIC:
        print("Missing UPSTOX_ACCESS_TOKEN or NTFY_TOPIC environment variable.", file=sys.stderr)
        return 1
    try:
        run_scan()
    except AuthError as e:
        log(str(e))
        cache = load_cache(datetime.now(IST).date())
        send_once(
            cache, CACHE_FILE, "AUTH_FAIL",
            f"🔑 <b>ARGON D35 | UPSTOX AUTH FAILED</b>\n{html.escape(str(e))}\nRefresh <code>UPSTOX_ACCESS_TOKEN</code>.",
            priority="high", tags="warning", ntfy_title="ARGON D35: UPSTOX AUTH FAILED",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
