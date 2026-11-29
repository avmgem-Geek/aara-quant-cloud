#!/usr/bin/env python3
"""
ARGON D35 cycle scanner (ALERTS ONLY) for Nifty 50 monthly options, using the Upstox API.

Cycle rules implemented (same as your previous script)
------------------------------------------------------
* Cycle start  = current monthly expiry - 27 calendar days (rolled forward to a trading day).
* Anchor       = OPEN of the 10:00 IST 1-minute bar on the start day, rounded to 100. Locked once.
* Entry legs   = SELL 3.0% CE/PE (current monthly), BUY 5.0% CE/PE wings (next monthly).
* Week 1 (trading days 1-5): a 3.00% touch from the anchor -> mandatory exit; redeploy with a fresh
  anchor at 10:00 on the next trading day (that new structure follows the W2-W4 rules).
* Week 2-4 (or after a redeploy): a 3.75% touch -> adjust the breached 3% leg and start a 4.50%
  true calendar. One alert per direction per cycle.
* T-1 (trading day before expiry): mandatory square-off reminder from 14:45.

Run it every ~5 minutes during market hours:   python argon_scanner.py scan
Print the saved cycle state:                    python argon_scanner.py status

Required env vars : UPSTOX_ACCESS_TOKEN, NTFY_TOPIC
Optional env vars : TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

Files (commit/cache them on a stateless runner):
  argon_cycle.json     persistent cycle state: anchor, day count, phase, sent-alert flags
  argon_cache.json     per-day cache (holidays, expiries) + system-alert dedup
  argon_eval_log.csv   one row per live evaluation

Alerts only. Nothing here places orders, and none of the rules has been backtested.
This is not financial advice.
"""
import csv
import json
import math
import os
import sys
from datetime import date, datetime, time as dtime, timedelta
from typing import NamedTuple, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

# ==============================================================================
# CONFIG
# ==============================================================================
IST = ZoneInfo("Asia/Kolkata")
BASE_URL = "https://api.upstox.com"
NIFTY_KEY = "NSE_INDEX|Nifty 50"
NIFTY_ENC = quote(NIFTY_KEY, safe="")  # NSE_INDEX%7CNifty%2050

MARKET_OPEN = dtime(9, 15)
MARKET_CLOSE = dtime(15, 32)        # includes a 2 minute grace for late cron runs
ANCHOR_TIME = dtime(10, 0)          # anchor = open of the bar that starts here
EXTREMES_FROM = dtime(9, 20)        # day high/low measured from here (from 10:00 on the start day)
T1_ALERT_TIME = dtime(14, 45)
MAX_DATA_LAG_MIN = 5                # skip live checks if the newest 1m bar is older than this

CYCLE_OFFSET_DAYS = 27              # cycle start = monthly expiry - 27 days
W1_DAYS = 5                         # week 1 = trading days 1..5
SELL_PCT = 3.0                      # short strikes at +/-3% of anchor
WING_PCT = 5.0                      # long strikes (next monthly) at +/-5%
W1_BREACH_PCT = 3.00                # week-1 mandatory exit trigger
W2_BREACH_PCT = 3.75                # week 2-4 adjustment trigger
CAL_PCT = 4.5                       # true-calendar strike distance
MIN_REDEPLOY_DAYS = 3               # don't redeploy if fewer trading days remain before the T-1 exit

CYCLE_FILE = "argon_cycle.json"
CACHE_FILE = "argon_cache.json"
EVAL_FILE = "argon_eval_log.csv"

UPSTOX_TOKEN = os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip()
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
TG_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

HEADERS = {"Accept": "application/json", "Authorization": f"Bearer {UPSTOX_TOKEN}"}

TITLE = "ARGON D35"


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
    """Round half up to the nearest 100 (Python's round() is banker's rounding)."""
    return int(math.floor(val / 100.0 + 0.5) * 100)


def cd(cycle: dict, key: str) -> Optional[date]:
    v = cycle.get(key)
    return date.fromisoformat(v) if v else None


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
    """Trading days from a to b, both inclusive."""
    out, cur = [], a
    while cur <= b:
        if is_trading_day(cur, holidays):
            out.append(cur)
        cur += timedelta(days=1)
    return out


def trading_day_index(start: date, d: date, holidays: set) -> int:
    """1 for the start day, 2 for the next trading day, and so on."""
    return len(trading_days_between(start, d, holidays))


# ==============================================================================
# NOTIFICATIONS (plain text; delivery-checked locks)
# ==============================================================================
def send_telegram(title: str, message: str) -> bool:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": f"{title}\n{message}"},
            timeout=15,
        )
        log(f"Telegram status={r.status_code}")
        return r.status_code == 200
    except Exception as e:
        # Type only: requests errors can embed the URL, which contains the bot token.
        log(f"Telegram error: {type(e).__name__}")
        return False


def send_ntfy(title: str, message: str, priority: str, tags: str) -> bool:
    try:
        r = requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": title, "Priority": priority, "Tags": tags},
            timeout=15,
        )
        log(f"ntfy status={r.status_code}")
        return r.status_code in (200, 201, 202)
    except Exception as e:
        log(f"ntfy error: {type(e).__name__}")
        return False


def notify(title: str, message: str, priority: str = "high", tags: str = "shield") -> bool:
    """True if at least one channel really delivered."""
    ntfy_ok = send_ntfy(title, message, priority, tags)
    tg_ok = send_telegram(title, message)
    return ntfy_ok or tg_ok


def send_once(store: dict, path: str, key: str, message: str,
              priority: str = "high", tags: str = "shield", title: str = TITLE) -> bool:
    """
    Send `message` and record `key` in store['sent'] (persisted to `path`) only if delivery succeeded.
    Returns True when sent now. Check `key in store['sent']` to know whether it has EVER been sent.
    """
    if key in store["sent"]:
        return False
    if notify(title, message, priority, tags):
        store["sent"].append(key)
        write_json(path, store)
        return True
    log(f"Delivery failed for {key}; will retry on the next run")
    return False


# ==============================================================================
# UPSTOX API
# ==============================================================================
def api_get(path: str, params: Optional[dict] = None, timeout: int = 20) -> Optional[dict]:
    """GET helper. Raises AuthError on 401/403; returns None on any other failure."""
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
    """Upstox candles: [timestamp, open, high, low, close, volume, oi], newest first."""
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
    """1-minute Nifty bars for one day (intraday endpoint for today, historical for past days)."""
    if d == today:
        path = f"/v3/historical-candle/intraday/{NIFTY_ENC}/minutes/1"
    else:
        ds = d.isoformat()
        path = f"/v3/historical-candle/{NIFTY_ENC}/minutes/1/{ds}/{ds}"
    js = api_get(path)
    bars = parse_candles((js or {}).get("data", {}).get("candles", []))
    return [b for b in bars if b.ts.date() == d]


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
    """
    (current monthly, next monthly). The current monthly is the first one whose T-1 exit date is
    today or later. Returns None if the next monthly is not listed (no guessing).
    """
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
    else:  # fall back to the last listed expiry of each calendar month
        by_ym = {}
        for e in sorted(all_exp):
            by_ym[(e.year, e.month)] = e
        monthly_list = sorted(by_ym.values())
    for i, m in enumerate(monthly_list):
        if today <= prev_trading_day(m, holidays):
            return (m, monthly_list[i + 1]) if i + 1 < len(monthly_list) else None
    return None


# ==============================================================================
# CACHE (per-day) AND CYCLE STATE (persistent)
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
        # AWAIT_ANCHOR -> ACTIVE -> (REDEPLOY_PENDING -> AWAIT_ANCHOR ...) -> DONE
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
    """Per-run context with cached day bars."""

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
# LEVELS AND MESSAGES
# ==============================================================================
def levels(anchor: float) -> dict:
    return {
        "ce_sell": round_100(anchor * (1 + SELL_PCT / 100)),
        "pe_sell": round_100(anchor * (1 - SELL_PCT / 100)),
        "ce_buy": round_100(anchor * (1 + WING_PCT / 100)),
        "pe_buy": round_100(anchor * (1 - WING_PCT / 100)),
        "trig_up": round_100(anchor * (1 + W2_BREACH_PCT / 100)),
        "trig_dn": round_100(anchor * (1 - W2_BREACH_PCT / 100)),
        "cal_up": round_100(anchor * (1 + CAL_PCT / 100)),
        "cal_dn": round_100(anchor * (1 - CAL_PCT / 100)),
    }


def fmt_d(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%d.%m.%Y")


def fmt_dm(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%d-%b")


def build_textbook(cycle: dict, spot: Optional[float], day_num: int) -> str:
    a = cycle["anchor"]
    L = levels(a)
    cur_dm, nxt_dm = fmt_dm(cycle["cur_monthly"]), fmt_dm(cycle["next_monthly"])
    redeploy = cycle["is_w2_redeploy"]
    label = ("WEEK-2 REDEPLOYMENT TEXTBOOK (FRESH ANCHOR)" if redeploy
             else "ARGON D35 ENTRY TEXTBOOK (28-DAY CYCLE)")
    lines = []
    if day_num > 1:
        lines.append(f"[LATE - first sent on day {day_num} of this structure; anchor is from the start day]")
    lines += [
        label,
        f"Trade Start: {fmt_d(cycle['start_day'])} (Day {day_num}) | T-1 Exit: {fmt_d(cycle['t1_exit'])}",
        f"Sell Expiry (Current): {fmt_d(cycle['cur_monthly'])}",
        f"Buy Expiry (Next): {fmt_d(cycle['next_monthly'])}",
        f"10:00 AM Spot: {cycle['raw_anchor']:.2f} | Rounded Anchor: {a}"
        + (f" | Live Spot: {spot:.1f}" if spot else ""),
        "",
        "1. ENTRY LEGS (DIAGONAL)",
        f"- SELL {SELL_PCT:.1f}%: {L['ce_sell']} CE & {L['pe_sell']} PE ({cur_dm})",
        f"- BUY {WING_PCT:.1f}%: {L['ce_buy']} CE & {L['pe_buy']} PE ({nxt_dm})",
        "",
    ]
    if not redeploy:
        lines += [
            f"2. WEEK-1 MANDATORY EXIT ({W1_BREACH_PCT:.2f}% touch, days 1-{W1_DAYS})",
            f"- Up {a * (1 + W1_BREACH_PCT / 100):.1f} ({L['ce_sell']} CE) | "
            f"Down {a * (1 - W1_BREACH_PCT / 100):.1f} ({L['pe_sell']} PE)",
            "- On a touch: exit all 4 legs and redeploy fresh at 10:00 next trading day.",
            "",
            f"3. W2-W4 ADJUSTMENT ROADMAP ({W2_BREACH_PCT:.2f}% touch)",
        ]
    else:
        lines += [f"2. W2-W4 RULES ({W2_BREACH_PCT:.2f}% touch)"]
    lines += [
        f"- Trigger: Up {a * (1 + W2_BREACH_PCT / 100):.1f} ({L['trig_up']} CE) | "
        f"Down {a * (1 - W2_BREACH_PCT / 100):.1f} ({L['trig_dn']} PE)",
        f"- {CAL_PCT:.2f}% true calendar: {L['cal_up']} CE (up) / {L['cal_dn']} PE (down)",
    ]
    return "\n".join(lines)


# ==============================================================================
# CYCLE ENGINE
# ==============================================================================
def anchor_price_from_bars(bars: list, allow_fallback: bool) -> Optional[float]:
    for b in bars:
        if b.ts.time() == ANCHOR_TIME:
            return b.o
    if allow_fallback:  # last close just before 10:00 (= price at 10:00:00)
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
            ctx.system_alert(f"GAP_ANCHOR_{sd}",
                             f"DATA GAP: no 10:00 bar found for start day {fmt_d(sd.isoformat())}. "
                             f"Cannot lock the anchor; will keep retrying.")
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
    first = next_trading_day(bd, ctx.holidays)
    if ctx.today < first:
        return False
    t1 = cd(cycle, "t1_exit")
    remaining = len(trading_days_between(first, t1, ctx.holidays))
    if remaining < MIN_REDEPLOY_DAYS:
        key = f"NO_REDEPLOY_{cycle_id(cycle)}"
        msg = (f"NO REDEPLOY: week-1 breach on {fmt_d(bd.isoformat())} and only {remaining} trading day(s) "
               f"remain before the T-1 exit ({fmt_d(cycle['t1_exit'])}). Cycle finished; stay flat.")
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
    cycle["checked_through"] = bd.isoformat()
    save_cycle(cycle)
    log(f"Redeploy structure #{cycle['redeploys']} starts {first}")
    return True


def day_extremes(cycle: dict, d: date, bars: list) -> Optional[tuple]:
    """(high, low) for the day, measured from 09:20 (from the 10:00 anchor bar on the start day)."""
    from_t = EXTREMES_FROM
    if d == cd(cycle, "start_day"):
        from_t = max(from_t, ANCHOR_TIME)
    sel = [b for b in bars if b.ts.time() >= from_t]
    if not sel:
        return None
    return max(b.h for b in sel), min(b.l for b in sel)


def apply_rules(cycle: dict, d: date, ext: tuple, ctx: Ctx, spot: Optional[float], late: bool) -> str:
    """Returns 'OK', 'BREACH' (week-1 exit, phase changed) or 'RETRY' (alert not delivered)."""
    anchor = cycle["anchor"]
    hi, lo = ext
    up = (hi - anchor) / anchor * 100.0
    dn = (anchor - lo) / anchor * 100.0
    start = cd(cycle, "start_day")
    cid = cycle_id(cycle)
    day_num = trading_day_index(start, d, ctx.holidays)
    is_w1 = (not cycle["is_w2_redeploy"]) and day_num <= W1_DAYS
    prefix = f"[LATE - found on replay of {fmt_d(d.isoformat())}] " if late else ""
    spot_txt = f"Live Spot {spot:.1f}" if spot else "Spot n/a"
    L = levels(anchor)
    cur_dm, nxt_dm = fmt_dm(cycle["cur_monthly"]), fmt_dm(cycle["next_monthly"])

    if is_w1:
        if max(up, dn) >= W1_BREACH_PCT:
            side = "UP" if up >= dn else "DOWN"
            leg = f"{L['ce_sell']} CE" if side == "UP" else f"{L['pe_sell']} PE"
            redeploy_day = next_trading_day(d, ctx.holidays)
            msg = (
                f"{prefix}WEEK-1 {W1_BREACH_PCT:.2f}% TOUCH - MANDATORY EXIT!\n"
                f"Day {day_num} high {hi:.1f} ({up:+.2f}%) / low {lo:.1f} ({-dn:+.2f}%) vs anchor {anchor} "
                f"[{side}, short leg {leg}]. {spot_txt}.\n"
                f"Action: close all 4 Argon legs. Fresh textbook at 10:00 on "
                f"{fmt_d(redeploy_day.isoformat())}."
            )
            key = f"W1_EXIT_{cid}"
            send_once(cycle, CYCLE_FILE, key, msg, priority="urgent", tags="rotating_light")
            if key not in cycle["sent"]:
                return "RETRY"  # not delivered: do not advance the state machine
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
            msg = (
                f"{prefix}W2-W4 {W2_BREACH_PCT:.2f}% TOUCH ({side}) - ADJUST & START {CAL_PCT:.2f}% CALENDAR!\n"
                f"Day {day_num} extreme {extreme:.1f} ({pct:+.2f}% vs anchor {anchor}). {spot_txt}.\n"
                f"1. Adjust breached {SELL_PCT:.1f}% leg: {breached_stk} {opt} ({cur_dm})\n"
                f"2. Fresh {CAL_PCT:.2f}% true calendar now:\n"
                f"   - SELL {cal_stk} {opt} ({cur_dm})\n"
                f"   - BUY  {cal_stk} {opt} ({nxt_dm})"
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
    send_once(cycle, CYCLE_FILE, key, build_textbook(cycle, spot, day_num), priority="high", tags="book")


def replay_past_days(cycle: dict, ctx: Ctx) -> str:
    """Evaluate every fully-completed trading day since the last check. 'OK', 'BREACH' or 'STOP'."""
    ct = cd(cycle, "checked_through")
    days = trading_days_between(ct + timedelta(days=1), ctx.today - timedelta(days=1), ctx.holidays)
    for d in days:
        bars = ctx.day_bars(d)
        if not bars:
            log(f"No candles for {d}; cannot evaluate that day yet.")
            ctx.system_alert(f"GAP_DAY_{d}",
                             f"DATA GAP: no 1-minute candles for {fmt_d(d.isoformat())}. Breach checks for that "
                             f"day are on hold until data returns.")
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
    anchor = cycle["anchor"]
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
    log(f"{rule} day {day_num} | spot {spot:.1f} anchor {anchor} | "
        f"high {row['day_high_pct']:+.2f}% low {row['day_low_pct']:+.2f}% | {row['result']}")


def advance(cycle: dict, ctx: Ctx) -> None:
    for _ in range(12):  # state-machine steps; the cap is a safety net
        phase = cycle["phase"]
        if phase == "DONE":
            log("Cycle finished (no redeploy). Nothing to do.")
            return
        if phase == "REDEPLOY_PENDING":
            if not start_redeploy(cycle, ctx):
                log("Redeploy pending for a later trading day.")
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
            ctx.system_alert("GAP_EXPIRY",
                             "DATA GAP: could not determine current/next monthly Nifty expiries "
                             "(next monthly may not be listed). Scanner paused.")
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

    # T-1 reminder (only while a structure is live)
    if (cycle["phase"] == "ACTIVE" and today == cd(cycle, "t1_exit") and ctx.t >= T1_ALERT_TIME):
        msg = (f"MANDATORY T-1 EXIT TODAY ({fmt_d(cycle['t1_exit'])})!\n"
               f"Expiry is tomorrow ({fmt_d(cycle['cur_monthly'])}). Square off all open Argon and "
               f"calendar legs between 15:10 and 15:25 IST.")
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
        send_once(cache, CACHE_FILE, "AUTH_FAIL",
                  f"{e}\nAccess tokens expire daily. Refresh UPSTOX_ACCESS_TOKEN.",
                  priority="high", tags="warning", title="ARGON D35: UPSTOX AUTH FAILED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
