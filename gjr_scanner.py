#!/usr/bin/env python3
"""
GJR2 BREAKOUT scanner (PAPER TRADE) for Nifty 50 options, using the Upstox API.

Modes:
  python gjr_scanner.py scan      # default. Run every ~5 min; acts only 10:20-13:00 IST
  python gjr_scanner.py resolve   # run once after 15:20 IST; simulates exits for open paper trades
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

import numpy as np
import requests

# ==============================================================================
# CONFIG
# ==============================================================================
IST = ZoneInfo("Asia/Kolkata")
BASE_URL = "https://api.upstox.com"
NIFTY_KEY = "NSE_INDEX|Nifty 50"
NIFTY_ENC = quote(NIFTY_KEY, safe="")

SCAN_START = dtime(10, 20)
SCAN_END = dtime(13, 0)
ORB_START = dtime(9, 15)
ORB_END = dtime(10, 15)
ORB_MIN_BARS = 50
BREAK_BUFFER = 0.001
FRESH_MAX_MIN = 15
MAX_DATA_LAG_MIN = 5

VOL_RATIO = 0.95
MIN_DTE_DAYS = 1
ITM_OFFSET = 100
LOT_SIZE = 65
ATM_IV_MAX_DIST = 100
GEX_BAND_PCT = 5.0
LOG_FILTERS_EVERY_RUN = True

G_OMEGA, G_ALPHA, G_GAMMA, G_BETA = 2.5e-6, 0.04, 0.12, 0.86

SL_PCT = 0.25
TRAIL_ACTIVATE = 0.35
TRAIL_GIVEBACK = 0.15
TIME_STOP_MIN = 60
HARD_EXIT = dtime(15, 15)
SLIPPAGE_PCT = 0.5
COST_POINTS = 1.5
RESOLVE_AFTER = dtime(15, 20)

STATE_FILE = "gjr_state.json"
TRADES_FILE = "gjr_trades.json"
EVAL_FILE = "gjr_eval_log.csv"
RESULTS_FILE = "gjr_results.csv"
DAILY_KEY = "GJR2_DAILY_TRADE"
DIVIDER = "────────────────────"

UPSTOX_TOKEN = os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip()
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
TG_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

HEADERS = {"Accept": "application/json", "Authorization": f"Bearer {UPSTOX_TOKEN}"}


# ==============================================================================
# SMALL HELPERS
# ==============================================================================
class AuthError(Exception):
    """Raised when Upstox rejects the access token (expired or invalid)."""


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


def sign_str(x: Optional[float]) -> str:
    if x is None:
        return ""
    return "NEG" if x < 0 else "POS"


def strip_html(text: str) -> str:
    clean = re.sub(r"<[^>]+>", "", text)
    return html.unescape(clean)


# ==============================================================================
# STATE & NOTIFICATIONS (Telegram HTML + clean ntfy text)
# ==============================================================================
def load_state(today_str: str) -> dict:
    data = read_json(STATE_FILE, {})
    if isinstance(data, dict) and data.get("date") == today_str:
        data.setdefault("sent", [])
        data.setdefault("gjr_vol", None)
        return data
    return {"date": today_str, "sent": [], "gjr_vol": None}


def save_state(state: dict) -> None:
    write_json(STATE_FILE, state)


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


def notify(ntfy_title: str, html_message: str, priority: str = "default", tags: str = "chart_with_upwards_trend") -> bool:
    plain = strip_html(html_message)
    ntfy_ok = send_ntfy(ntfy_title, plain, priority, tags)
    tg_ok = send_telegram(html_message)
    return ntfy_ok or tg_ok


def send_once(state: dict, key: str, ntfy_title: str, html_message: str,
              priority: str = "urgent", tags: str = "rocket") -> bool:
    if key in state["sent"]:
        log(f"Already sent today: {key}")
        return False
    if notify(ntfy_title, html_message, priority, tags):
        state["sent"].append(key)
        save_state(state)
        return True
    log(f"Delivery failed for {key}; will retry on next run")
    return False


# ==============================================================================
# UPSTOX API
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


def get_nse_holidays() -> set:
    js = api_get("/v2/market/holidays", timeout=15)
    holidays = set()
    for item in (js or {}).get("data", []):
        closed = item.get("closed_exchanges") or []
        if "NSE" in closed or "NFO" in closed:
            try:
                holidays.add(date.fromisoformat(item["date"]))
            except (ValueError, KeyError, TypeError):
                pass
    return holidays


def get_target_expiry(today: date) -> Optional[date]:
    js = api_get("/v2/option/contract", params={"instrument_key": NIFTY_KEY})
    if not js:
        return None
    expiries = set()
    for c in js.get("data", []):
        try:
            if c.get("expiry"):
                expiries.add(date.fromisoformat(c["expiry"]))
        except ValueError:
            pass
    cutoff = today + timedelta(days=MIN_DTE_DAYS)
    return next((e for e in sorted(expiries) if e >= cutoff), None)


def fetch_today_bars(today: date) -> list:
    js = api_get(f"/v3/historical-candle/intraday/{NIFTY_ENC}/minutes/1")
    bars = parse_candles((js or {}).get("data", {}).get("candles", []))
    return [b for b in bars if b.ts.date() == today]


def fetch_option_chain(expiry: date) -> list:
    js = api_get("/v2/option/chain", params={"instrument_key": NIFTY_KEY, "expiry_date": expiry.isoformat()})
    return (js or {}).get("data", []) or []


def compute_gjr_vol(today: date) -> Optional[float]:
    from_dt = (today - timedelta(days=400)).isoformat()
    to_dt = (today - timedelta(days=1)).isoformat()
    js = api_get(f"/v3/historical-candle/{NIFTY_ENC}/days/1/{to_dt}/{from_dt}")
    bars = parse_candles((js or {}).get("data", {}).get("candles", []))
    if len(bars) < 50:
        log("GJR vol: insufficient daily history")
        return None
    closes = np.array([b.c for b in bars], dtype=float)
    rets = np.diff(np.log(closes))
    s2 = float(np.var(rets))
    for ret in rets:
        ind = 1.0 if ret < 0 else 0.0
        s2 = G_OMEGA + (G_ALPHA + G_GAMMA * ind) * ret * ret + G_BETA * s2
    vol = float(np.sqrt(252.0 * s2))
    if not (0.05 <= vol <= 0.60):
        log(f"GJR vol {vol:.3f} outside sanity range; discarding")
        return None
    return vol


def get_gjr_vol(state: dict, today: date) -> Optional[float]:
    if state.get("gjr_vol"):
        return float(state["gjr_vol"])
    vol = compute_gjr_vol(today)
    if vol is not None:
        state["gjr_vol"] = vol
        save_state(state)
    return vol


def analyse_chain(chain: list, spot: float) -> dict:
    by_strike = {}
    iv_candidates = []
    net_gex = 0.0
    net_gex_band = 0.0
    for row in chain:
        stk = int(round(fnum(row.get("strike_price"))))
        if stk <= 0:
            continue
        legs = {}
        for side, key in (("CE", "call_options"), ("PE", "put_options")):
            opt = row.get(key) or {}
            md = opt.get("market_data") or {}
            gk = opt.get("option_greeks") or {}
            legs[side] = {
                "key": opt.get("instrument_key"),
                "ltp": fnum(md.get("ltp")),
                "bid": fnum(md.get("bid_price")),
                "ask": fnum(md.get("ask_price")),
                "oi": fnum(md.get("oi")),
                "gamma": fnum(gk.get("gamma")),
                "iv": fnum(gk.get("iv")),
            }
        by_strike[stk] = legs
        ce, pe = legs["CE"], legs["PE"]
        if ce["iv"] > 0 and pe["iv"] > 0:
            iv_candidates.append((abs(stk - spot), (ce["iv"] + pe["iv"]) / 2.0 / 100.0))
        g = (ce["gamma"] * ce["oi"] - pe["gamma"] * pe["oi"]) * LOT_SIZE * spot * spot
        net_gex += g
        if abs(stk - spot) <= spot * GEX_BAND_PCT / 100.0:
            net_gex_band += g
    atm_iv = None
    if iv_candidates:
        dist, iv = min(iv_candidates)
        if dist <= ATM_IV_MAX_DIST:
            atm_iv = iv
    return {"by_strike": by_strike, "atm_iv": atm_iv, "net_gex": net_gex, "net_gex_band": net_gex_band}


# ==============================================================================
# SIGNAL LOGIC
# ==============================================================================
def find_latest_cross(closed_post_bars: list, orb_hi: float, orb_lo: float):
    up_trig = orb_hi * (1.0 + BREAK_BUFFER)
    dn_trig = orb_lo * (1.0 - BREAK_BUFFER)
    prev = 0
    cross = None
    for b in closed_post_bars:
        z = 1 if b.c > up_trig else (-1 if b.c < dn_trig else 0)
        if z != 0 and z != prev:
            cross = (z, b)
        prev = z
    return cross


EVAL_FIELDS = [
    "ts", "spot", "orb_hi", "orb_lo", "cross_dir", "cross_age_min", "holding", "expiry",
    "atm_iv", "gjr_vol", "net_gex_sign", "net_gex_band_sign", "vol_ok", "gex_ok",
    "strike", "ltp", "bid", "ask", "decision", "reason",
]


def run_scan() -> None:
    now = datetime.now(IST)
    today = now.date()
    cur_t = now.time()
    log(f"GJR2 scan at {now:%Y-%m-%d %H:%M:%S} IST")

    holidays = get_nse_holidays()
    if today.weekday() >= 5 or today in holidays:
        log("Market closed (weekend/holiday).")
        return
    if not (SCAN_START <= cur_t <= SCAN_END):
        log(f"Outside scan window ({SCAN_START:%H:%M}-{SCAN_END:%H:%M} IST).")
        return

    state = load_state(today.isoformat())
    if DAILY_KEY in state["sent"]:
        log("Today's GJR2 paper trade already alerted. Exiting.")
        return

    bars = fetch_today_bars(today)
    if not bars:
        log("No intraday candles returned.")
        return
    lag_min = (now - bars[-1].ts).total_seconds() / 60.0
    if lag_min > MAX_DATA_LAG_MIN + 1:
        log(f"Latest bar is {lag_min:.0f} min old; data stale. Exiting.")
        return

    orb_bars = [b for b in bars if ORB_START <= b.ts.time() < ORB_END]
    if len(orb_bars) < ORB_MIN_BARS:
        log(f"Opening range incomplete ({len(orb_bars)} bars). Exiting.")
        return
    orb_hi = max(b.h for b in orb_bars)
    orb_lo = min(b.l for b in orb_bars)
    spot = bars[-1].c

    ev = {"ts": now.isoformat(timespec="seconds"), "spot": round(spot, 2),
          "orb_hi": round(orb_hi, 2), "orb_lo": round(orb_lo, 2)}

    def done(decision: str, reason: str) -> None:
        ev.update(decision=decision, reason=reason)
        append_csv(EVAL_FILE, EVAL_FIELDS, ev)
        log(f"{decision}: {reason} | spot {spot:.1f} ORB [{orb_lo:.1f}, {orb_hi:.1f}]")

    closed_post = [b for b in bars
                   if b.ts.time() >= ORB_END and b.ts + timedelta(minutes=1) <= now]
    cross = find_latest_cross(closed_post, orb_hi, orb_lo)
    cross_reason = None
    direction = 0
    cross_bar = None
    if cross is None:
        cross_reason = "NO_CROSS"
    else:
        direction, cross_bar = cross
        age_min = (now - (cross_bar.ts + timedelta(minutes=1))).total_seconds() / 60.0
        holding = (spot > orb_hi) if direction > 0 else (spot < orb_lo)
        ev.update(cross_dir="UP" if direction > 0 else "DOWN",
                  cross_age_min=round(age_min, 1), holding=holding)
        if age_min > FRESH_MAX_MIN:
            cross_reason = "STALE_CROSS"
        elif not holding:
            cross_reason = "BREAKOUT_FAILED"

    exp = None
    info = None
    gjr_vol = None
    if cross_reason is None or LOG_FILTERS_EVERY_RUN:
        exp = get_target_expiry(today)
        if exp:
            chain = fetch_option_chain(exp)
            if chain:
                info = analyse_chain(chain, spot)
        gjr_vol = get_gjr_vol(state, today)
        ev.update(expiry=exp.isoformat() if exp else "", gjr_vol=round(gjr_vol, 4) if gjr_vol else "")
        if info:
            ev.update(atm_iv=round(info["atm_iv"], 4) if info["atm_iv"] else "",
                      net_gex_sign=sign_str(info["net_gex"]),
                      net_gex_band_sign=sign_str(info["net_gex_band"]))

    if cross_reason:
        return done("NO_SIGNAL", cross_reason)

    if info is None or gjr_vol is None or info["atm_iv"] is None:
        missing = [n for n, ok in (("expiry/chain", info is not None),
                                   ("gjr_vol", gjr_vol is not None),
                                   ("atm_iv", info is not None and info["atm_iv"] is not None)) if not ok]
        return done("NO_SIGNAL", "DATA_MISSING:" + "+".join(missing))

    vol_ok = gjr_vol >= VOL_RATIO * info["atm_iv"]
    gex_ok = info["net_gex"] < 0
    ev.update(vol_ok=vol_ok, gex_ok=gex_ok)
    if not vol_ok:
        return done("NO_SIGNAL", "VOL_FILTER")
    if not gex_ok:
        return done("NO_SIGNAL", "GEX_FILTER")

    atm_50 = int(round(spot / 50.0)) * 50
    side = "CE" if direction > 0 else "PE"
    strike = atm_50 - ITM_OFFSET if direction > 0 else atm_50 + ITM_OFFSET
    leg = info["by_strike"].get(strike, {}).get(side)
    if not leg or leg["ltp"] <= 0:
        ev.update(strike=strike)
        return done("NO_SIGNAL", "NO_PREMIUM")
    ev.update(strike=strike, ltp=leg["ltp"], bid=leg["bid"], ask=leg["ask"])

    is_up = direction > 0
    header = "🚀 <b>GJR2 BREAKOUT | BUY CALL (PAPER)</b>" if is_up else "📉 <b>GJR2 BREAKOUT | BUY PUT (PAPER)</b>"
    edge_txt = f"🔺 Above ORB High <code>{orb_hi:,.1f}</code>" if is_up else f"🔻 Below ORB Low <code>{orb_lo:,.1f}</code>"
    exp_str = f"{exp:%d %b}".upper()

    msg = (
        f"{header}\n"
        f"📅 <code>{today:%d %b %Y}</code> · <code>{now:%H:%M} IST</code>\n"
        f"{DIVIDER}\n"
        f"🎯 <b>CONTRACT:</b> <b><code>{strike:,} {side}</code></b> (<code>{exp_str}</code>)\n"
        f"💵 <b>LTP:</b> <code>₹{leg['ltp']:.1f}</code> (Bid <code>{leg['bid']:.1f}</code> / Ask <code>{leg['ask']:.1f}</code>)\n"
        f"{DIVIDER}\n"
        f"📊 <b>BREAKOUT &amp; REGIME</b>\n"
        f"• <b>Spot:</b> <code>{spot:,.1f}</code> ({edge_txt})\n"
        f"• <b>Cross Bar:</b> <code>{cross_bar.ts:%H:%M}</code> (<code>{ev['cross_age_min']:.0f}m</code> ago)\n"
        f"• <b>Volatility:</b> GJR <code>{gjr_vol*100:.1f}%</code> vs IV <code>{info['atm_iv']*100:.1f}%</code> ✅\n"
        f"• <b>Dealer Gamma:</b> Net GEX Negative ✅\n"
        f"{DIVIDER}\n"
        f"🛡️ <b>PAPER EXIT RULES</b>\n"
        f"• <b>SL:</b> <code>-{SL_PCT*100:.0f}%</code> | <b>Trail:</b> after <code>+{TRAIL_ACTIVATE*100:.0f}%</code>\n"
        f"• <b>Time Stop:</b> <code>{TIME_STOP_MIN}m</code> | <b>Hard Exit:</b> <code>{HARD_EXIT:%H:%M} IST</code>"
    )
    tags = "rocket" if is_up else "chart_with_downwards_trend"
    if not send_once(state, DAILY_KEY, "GJR2 BREAKOUT", msg, "urgent", tags):
        return done("ERROR", "ALERT_NOT_SENT")

    trades = read_json(TRADES_FILE, [])
    trades.append({
        "id": f"{today.isoformat()}-{side}", "date": today.isoformat(),
        "signal_ts": now.isoformat(timespec="seconds"), "side": side, "strike": strike,
        "expiry": exp.isoformat(), "instrument_key": leg["key"], "ltp_at_alert": leg["ltp"],
        "bid": leg["bid"], "ask": leg["ask"], "spot": spot, "orb_hi": orb_hi, "orb_lo": orb_lo,
        "status": "OPEN", "attempts": 0,
    })
    write_json(TRADES_FILE, trades)
    action = "BUY CALL" if is_up else "BUY PUT"
    done("SIGNAL", f"{action} {strike} {side}")


# ==============================================================================
# PAPER-TRADE RESOLVER
# ==============================================================================
def simulate_paper_trade(bars: list, signal_ts: datetime) -> Optional[dict]:
    entry_min = signal_ts.replace(second=0, microsecond=0) + timedelta(minutes=1)
    path = [b for b in bars if b.ts >= entry_min]
    if not path:
        return None

    slip = SLIPPAGE_PCT / 100.0
    entry_bar = path[0]
    entry_px = entry_bar.o * (1.0 + slip)
    sl_px = entry_px * (1.0 - SL_PCT)
    time_stop_ts = entry_bar.ts + timedelta(minutes=TIME_STOP_MIN)
    peak = entry_px
    min_low = entry_px
    trail_on = False
    exit_px = exit_ts = reason = None

    for b in path:
        if b.ts.time() >= HARD_EXIT:
            exit_px, exit_ts, reason = b.o, b.ts, "HARD_EXIT"
            break
        if b.ts >= time_stop_ts:
            exit_px, exit_ts, reason = b.o, b.ts, "TIME_STOP"
            break
        min_low = min(min_low, b.l)
        stop = sl_px
        if trail_on:
            stop = max(stop, peak * (1.0 - TRAIL_GIVEBACK))
        stop_name = "TRAIL_STOP" if trail_on else "STOP_LOSS"
        if b.o <= stop:
            exit_px, exit_ts, reason = b.o, b.ts, stop_name
            break
        if b.l <= stop:
            exit_px, exit_ts, reason = stop, b.ts, stop_name
            break
        peak = max(peak, b.h)
        if not trail_on and peak >= entry_px * (1.0 + TRAIL_ACTIVATE):
            trail_on = True

    if exit_px is None:
        last = path[-1]
        exit_px, exit_ts, reason = last.c, last.ts, "DATA_END"

    exit_net = exit_px * (1.0 - slip)
    pnl_pts = exit_net - entry_px - COST_POINTS
    return {
        "entry_ts": entry_bar.ts.isoformat(timespec="seconds"),
        "entry_px": round(entry_px, 2),
        "exit_ts": exit_ts.isoformat(timespec="seconds"),
        "exit_px": round(exit_net, 2),
        "exit_reason": reason,
        "pnl_pts": round(pnl_pts, 2),
        "pnl_pct": round(pnl_pts / entry_px * 100.0, 2),
        "pnl_rs_per_lot": round(pnl_pts * LOT_SIZE, 0),
        "mfe_pct": round((peak / entry_px - 1.0) * 100.0, 2),
        "mae_pct": round((min_low / entry_px - 1.0) * 100.0, 2),
        "minutes_held": round((exit_ts - entry_bar.ts).total_seconds() / 60.0),
    }


RESULT_FIELDS = [
    "id", "date", "side", "strike", "expiry", "signal_ts", "entry_ts", "entry_px", "exit_ts",
    "exit_px", "exit_reason", "pnl_pts", "pnl_pct", "pnl_rs_per_lot", "mfe_pct", "mae_pct",
    "minutes_held", "spot", "orb_hi", "orb_lo",
]


def fetch_option_bars(instrument_key: str, trade_date: date, today: date) -> list:
    enc = quote(instrument_key, safe="")
    if trade_date == today:
        path = f"/v3/historical-candle/intraday/{enc}/minutes/1"
    else:
        ds = trade_date.isoformat()
        path = f"/v3/historical-candle/{enc}/minutes/1/{ds}/{ds}"
    js = api_get(path)
    bars = parse_candles((js or {}).get("data", {}).get("candles", []))
    return [b for b in bars if b.ts.date() == trade_date]


def print_summary(trades: list) -> None:
    closed = [t for t in trades if t.get("status") == "CLOSED"]
    if not closed:
        return
    pcts = [fnum(t.get("pnl_pct")) for t in closed]
    wins = sum(1 for p in pcts if p > 0)
    log(f"Paper summary: {len(closed)} trades | win rate {wins/len(closed)*100:.0f}% | "
        f"avg {sum(pcts)/len(pcts):+.1f}% | total {sum(pcts):+.1f}% (sum of per-trade %)")


def resolve_paper_trades() -> None:
    now = datetime.now(IST)
    today = now.date()
    trades = read_json(TRADES_FILE, [])
    open_trades = [t for t in trades if t.get("status") == "OPEN"]
    if not open_trades:
        log("No open paper trades.")
        print_summary(trades)
        return

    for t in open_trades:
        tdate = date.fromisoformat(t["date"])
        if tdate == today and now.time() < RESOLVE_AFTER:
            log(f"{t['id']}: too early to resolve today's trade.")
            continue
        if not t.get("instrument_key"):
            t["status"] = "NO_DATA"
            continue

        bars = fetch_option_bars(t["instrument_key"], tdate, today)
        res = simulate_paper_trade(bars, datetime.fromisoformat(t["signal_ts"])) if bars else None
        if res is None:
            t["attempts"] = t.get("attempts", 0) + 1
            if tdate < today and t["attempts"] >= 3:
                t["status"] = "NO_DATA"
            log(f"{t['id']}: no option candles yet (attempt {t['attempts']}).")
            continue

        t.update(res)
        t["status"] = "CLOSED"
        append_csv(RESULTS_FILE, RESULT_FIELDS, t)
        pnl_icon = "🟢" if t["pnl_pct"] >= 0 else "🔴"
        res_msg = (
            f"📝 <b>GJR2 PAPER RESULT</b>\n"
            f"🎯 <b><code>{t['strike']:,} {t['side']}</code></b> (<code>{t['expiry']}</code>)\n"
            f"{DIVIDER}\n"
            f"• <b>Exit Reason:</b> <code>{t['exit_reason']}</code>\n"
            f"• <b>Fill:</b> <code>₹{t['entry_px']}</code> → <code>₹{t['exit_px']}</code>\n"
            f"• <b>Net P&amp;L:</b> {pnl_icon} <b><code>{t['pnl_pct']:+.1f}%</code></b> (<code>₹{t['pnl_rs_per_lot']:+.0f}/lot</code>)\n"
            f"• <b>Excursion:</b> Peak <code>{t['mfe_pct']:+.1f}%</code> | Worst <code>{t['mae_pct']:+.1f}%</code>\n"
            f"• <b>Duration:</b> <code>{t['minutes_held']} mins</code>"
        )
        notify("GJR2 PAPER RESULT", res_msg, priority="low", tags="memo")
        log(f"{t['id']}: closed {t['exit_reason']} {t['pnl_pct']:+.1f}%")

    write_json(TRADES_FILE, trades)
    print_summary(trades)


# ==============================================================================
# ENTRY POINT
# ==============================================================================
def main() -> int:
    if not UPSTOX_TOKEN or not NTFY_TOPIC:
        print("Missing UPSTOX_ACCESS_TOKEN or NTFY_TOPIC environment variable.", file=sys.stderr)
        return 1
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else "scan"
    try:
        if mode == "resolve":
            resolve_paper_trades()
        elif mode == "scan":
            run_scan()
        else:
            print(f"Unknown mode '{mode}'. Use 'scan' or 'resolve'.", file=sys.stderr)
            return 1
    except AuthError as e:
        log(str(e))
        state = load_state(datetime.now(IST).date().isoformat())
        send_once(
            state, "AUTH_FAIL", "GJR2 SCANNER: UPSTOX AUTH FAILED",
            f"🔑 <b>GJR2 | UPSTOX AUTH FAILED</b>\n{html.escape(str(e))}\nRefresh <code>UPSTOX_ACCESS_TOKEN</code>.",
            priority="high", tags="warning",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
