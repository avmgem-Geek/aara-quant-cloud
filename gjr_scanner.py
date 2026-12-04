#!/usr/bin/env python3
"""
GJR2 BREAKOUT scanner & live paper-trade tracker for NIFTY 50 & BANKNIFTY options.
Supports up to 1 CE + 1 PE paper trade per index per day (sequentially, never overlapping)
and tags Trade #1 vs Trade #2 in gjr_results.csv for month-end statistical comparison.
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
# INDEX CONFIGURATIONS (NIFTY 50 & BANKNIFTY)
# ==============================================================================
INDICES = {
    "NIFTY": {
        "label": "NIFTY 50",
        "key": "NSE_INDEX|Nifty 50",
        "step": 50,
        "itm_offset": 100,
        "lot_size": 65,
        "atm_iv_max_dist": 100,
    },
    "BANKNIFTY": {
        "label": "BANKNIFTY",
        "key": "NSE_INDEX|Nifty Bank",
        "step": 100,
        "itm_offset": 200,
        "lot_size": 30,
        "atm_iv_max_dist": 200,
    },
}

# ==============================================================================
# STRATEGY & PAPER EXECUTION CONFIG
# ==============================================================================
IST = ZoneInfo("Asia/Kolkata")
BASE_URL = "https://api.upstox.com"

MARKET_OPEN = dtime(9, 15)
MARKET_CLOSE = dtime(15, 32)
SCAN_START = dtime(10, 20)
SCAN_END = dtime(14, 15)        # Extended to 14:15 IST to capture afternoon reversal breakouts
ORB_START = dtime(9, 15)
ORB_END = dtime(10, 15)
ORB_MIN_BARS = 50
BREAK_BUFFER = 0.001
FRESH_MAX_MIN = 15
MAX_DATA_LAG_MIN = 5

VOL_RATIO = 0.95
MIN_DTE_DAYS = 1
GEX_BAND_PCT = 5.0
LOG_FILTERS_EVERY_RUN = True

G_OMEGA, G_ALPHA, G_GAMMA, G_BETA = 2.5e-6, 0.04, 0.12, 0.86

# Paper Exit & Milestone Rules
SL_PCT = 0.25               # -25% hard stop loss
TRAIL_ACTIVATE = 0.35       # Activate trailing stop at +35%
TRAIL_GIVEBACK = 0.15       # Exit on 15% pullback from peak once trailing is active
TIME_STOP_MIN = 60          # Exit after 60 minutes if neither SL nor Trail hit
HARD_EXIT = dtime(15, 15)   # Square off all open paper trades at 15:15 IST
EVENING_REPORT_TIME = dtime(15, 20)
SLIPPAGE_PCT = 0.5          # 0.5% slippage on entry and exit
COST_POINTS = 1.5           # Brokerage/STT friction per round-trip in option points
MILESTONES = [10, 20, 30]   # Profit alert milestones (%)

STATE_FILE = "gjr_state.json"
TRADES_FILE = "gjr_trades.json"
EVAL_FILE = "gjr_eval_log.csv"
RESULTS_FILE = "gjr_results.csv"
DIVIDER = "────────────────────"

UPSTOX_TOKEN = os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip()
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
TG_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

HEADERS = {"Accept": "application/json", "Authorization": f"Bearer {UPSTOX_TOKEN}"}


# ==============================================================================
# HELPERS
# ==============================================================================
class AuthError(Exception):
    """Upstox rejected the access token."""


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
# STATE & NOTIFICATIONS
# ==============================================================================
def load_state(today_str: str) -> dict:
    data = read_json(STATE_FILE, {})
    if isinstance(data, dict) and data.get("date") == today_str:
        data.setdefault("sent", [])
        data.setdefault("gjr_vol", {})
        if not isinstance(data["gjr_vol"], dict):
            data["gjr_vol"] = {}
        return data
    return {"date": today_str, "sent": [], "gjr_vol": {}}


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


def get_target_expiry(inst_key: str, today: date) -> Optional[date]:
    js = api_get("/v2/option/contract", params={"instrument_key": inst_key})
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


def fetch_today_bars(inst_key: str, today: date) -> list:
    enc = quote(inst_key, safe="")
    js = api_get(f"/v3/historical-candle/intraday/{enc}/minutes/1")
    bars = parse_candles((js or {}).get("data", {}).get("candles", []))
    return [b for b in bars if b.ts.date() == today]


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


def fetch_option_chain(inst_key: str, expiry: date) -> list:
    js = api_get("/v2/option/chain", params={"instrument_key": inst_key, "expiry_date": expiry.isoformat()})
    return (js or {}).get("data", []) or []


def compute_gjr_vol(inst_key: str, today: date) -> Optional[float]:
    enc = quote(inst_key, safe="")
    from_dt = (today - timedelta(days=400)).isoformat()
    to_dt = (today - timedelta(days=1)).isoformat()
    js = api_get(f"/v3/historical-candle/{enc}/days/1/{to_dt}/{from_dt}")
    bars = parse_candles((js or {}).get("data", {}).get("candles", []))
    if len(bars) < 50:
        log(f"GJR vol ({inst_key}): insufficient daily history")
        return None
    closes = np.array([b.c for b in bars], dtype=float)
    rets = np.diff(np.log(closes))
    s2 = float(np.var(rets))
    for ret in rets:
        ind = 1.0 if ret < 0 else 0.0
        s2 = G_OMEGA + (G_ALPHA + G_GAMMA * ind) * ret * ret + G_BETA * s2
    vol = float(np.sqrt(252.0 * s2))
    if not (0.05 <= vol <= 0.65):
        log(f"GJR vol {vol:.3f} outside sanity range; discarding")
        return None
    return vol


def get_gjr_vol(state: dict, idx_code: str, inst_key: str, today: date) -> Optional[float]:
    if state["gjr_vol"].get(idx_code):
        return float(state["gjr_vol"][idx_code])
    vol = compute_gjr_vol(inst_key, today)
    if vol is not None:
        state["gjr_vol"][idx_code] = vol
        save_state(state)
    return vol


def analyse_chain(chain: list, spot: float, lot_size: int, max_iv_dist: int) -> dict:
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
        g = (ce["gamma"] * ce["oi"] - pe["gamma"] * pe["oi"]) * lot_size * spot * spot
        net_gex += g
        if abs(stk - spot) <= spot * GEX_BAND_PCT / 100.0:
            net_gex_band += g
    atm_iv = None
    if iv_candidates:
        dist, iv = min(iv_candidates)
        if dist <= max_iv_dist:
            atm_iv = iv
    return {"by_strike": by_strike, "atm_iv": atm_iv, "net_gex": net_gex, "net_gex_band": net_gex_band}


# ==============================================================================
# SIGNAL ENTRY SCANNER (UP TO 1 CE + 1 PE PER INDEX PER DAY, NO OVERLAP)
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
    "ts", "index", "spot", "orb_hi", "orb_lo", "cross_dir", "cross_age_min", "holding", "expiry",
    "atm_iv", "gjr_vol", "net_gex_sign", "net_gex_band_sign", "vol_ok", "gex_ok",
    "strike", "ltp", "bid", "ask", "decision", "reason",
]


def scan_index_entry(idx_code: str, cfg: dict, state: dict, now: datetime, today: date) -> None:
    trades = read_json(TRADES_FILE, [])
    today_idx_trades = [t for t in trades if t.get("date") == today.isoformat() and t.get("index") == idx_code]

    # Guard 1: Never open a second position on the same index while one is still OPEN
    if any(t.get("status") == "OPEN" for t in today_idx_trades):
        log(f"[{idx_code}] Active paper trade still OPEN; waiting for exit before scanning next direction.")
        return

    # Guard 2: Max 1 CE + 1 PE per index per day (2 trades max per index)
    ce_done = f"GJR2_TRADE_{idx_code}_CE" in state["sent"]
    pe_done = f"GJR2_TRADE_{idx_code}_PE" in state["sent"]
    if ce_done and pe_done:
        log(f"[{idx_code}] Both CE and PE paper trades already taken today.")
        return

    inst_key = cfg["key"]
    bars = fetch_today_bars(inst_key, today)
    if not bars:
        log(f"[{idx_code}] No intraday candles returned.")
        return
    lag_min = (now - bars[-1].ts).total_seconds() / 60.0
    if lag_min > MAX_DATA_LAG_MIN + 1:
        log(f"[{idx_code}] Latest bar is {lag_min:.0f} min old; data stale.")
        return

    orb_bars = [b for b in bars if ORB_START <= b.ts.time() < ORB_END]
    if len(orb_bars) < ORB_MIN_BARS:
        log(f"[{idx_code}] Opening range incomplete ({len(orb_bars)} bars).")
        return
    orb_hi = max(b.h for b in orb_bars)
    orb_lo = min(b.l for b in orb_bars)
    spot = bars[-1].c

    ev = {"ts": now.isoformat(timespec="seconds"), "index": idx_code, "spot": round(spot, 2),
          "orb_hi": round(orb_hi, 2), "orb_lo": round(orb_lo, 2)}

    def done(decision: str, reason: str) -> None:
        ev.update(decision=decision, reason=reason)
        append_csv(EVAL_FILE, EVAL_FIELDS, ev)
        log(f"[{idx_code}] {decision}: {reason} | spot {spot:.1f} ORB [{orb_lo:.1f}, {orb_hi:.1f}]")

    closed_post = [b for b in bars if b.ts.time() >= ORB_END and b.ts + timedelta(minutes=1) <= now]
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
        elif direction > 0 and ce_done:
            cross_reason = "CE_ALREADY_TRADED_TODAY"
        elif direction < 0 and pe_done:
            cross_reason = "PE_ALREADY_TRADED_TODAY"

    exp = None
    info = None
    gjr_vol = None
    if cross_reason is None or LOG_FILTERS_EVERY_RUN:
        exp = get_target_expiry(inst_key, today)
        if exp:
            chain = fetch_option_chain(inst_key, exp)
            if chain:
                info = analyse_chain(chain, spot, cfg["lot_size"], cfg["atm_iv_max_dist"])
        gjr_vol = get_gjr_vol(state, idx_code, inst_key, today)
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

    step = cfg["step"]
    atm = int(round(spot / float(step))) * step
    side = "CE" if direction > 0 else "PE"
    side_key = f"GJR2_TRADE_{idx_code}_{side}"
    trade_seq = len(today_idx_trades) + 1
    trade_tag = f"TRADE_{trade_seq}"

    strike = atm - cfg["itm_offset"] if direction > 0 else atm + cfg["itm_offset"]
    leg = info["by_strike"].get(strike, {}).get(side)
    if not leg or leg["ltp"] <= 0:
        ev.update(strike=strike)
        return done("NO_SIGNAL", "NO_PREMIUM")

    raw_entry = leg["ask"] if leg["ask"] > 0 else leg["ltp"]
    est_entry_px = round(raw_entry * (1.0 + SLIPPAGE_PCT / 100.0), 2)
    sl_px = round(est_entry_px * (1.0 - SL_PCT), 2)
    t10_px = round(est_entry_px * 1.10, 2)
    t20_px = round(est_entry_px * 1.20, 2)
    t30_px = round(est_entry_px * 1.30, 2)

    ev.update(strike=strike, ltp=leg["ltp"], bid=leg["bid"], ask=leg["ask"])

    is_up = direction > 0
    header = (
        f"🚀 <b>GJR2 {idx_code} | BUY CALL (#{trade_seq} PAPER)</b>"
        if is_up
        else f"📉 <b>GJR2 {idx_code} | BUY PUT (#{trade_seq} PAPER)</b>"
    )
    edge_txt = f"🔺 Above ORB High <code>{orb_hi:,.1f}</code>" if is_up else f"🔻 Below ORB Low <code>{orb_lo:,.1f}</code>"
    exp_str = f"{exp:%d %b}".upper()
    lot_sz = cfg["lot_size"]

    msg = (
        f"{header}\n"
        f"📅 <code>{today:%d %b %Y}</code> · <code>{now:%H:%M} IST</code> (<code>{trade_tag}</code>)\n"
        f"{DIVIDER}\n"
        f"🎯 <b>CONTRACT:</b> <b><code>{idx_code} {strike:,} {side}</code></b> (<code>{exp_str}</code> · <code>{lot_sz} qty</code>)\n"
        f"💵 <b>Paper Entry Fill:</b> <b><code>₹{est_entry_px:.2f}</code></b> (LTP <code>₹{leg['ltp']:.1f}</code>)\n"
        f"🛑 <b>Hard SL (-25%):</b> <code>₹{sl_px:.2f}</code>\n"
        f"🎯 <b>Targets:</b> <code>10%: ₹{t10_px:.1f}</code> | <code>20%: ₹{t20_px:.1f}</code> | <code>30%: ₹{t30_px:.1f}</code>\n"
        f"{DIVIDER}\n"
        f"📊 <b>BREAKOUT &amp; REGIME</b>\n"
        f"• <b>{cfg['label']} Spot:</b> <code>{spot:,.1f}</code> ({edge_txt})\n"
        f"• <b>Cross Bar:</b> <code>{cross_bar.ts:%H:%M}</code> (<code>{ev['cross_age_min']:.0f}m</code> ago)\n"
        f"• <b>Volatility:</b> GJR <code>{gjr_vol*100:.1f}%</code> vs IV <code>{info['atm_iv']*100:.1f}%</code> ✅\n"
        f"• <b>Dealer Gamma:</b> Net GEX Negative ✅\n"
        f"{DIVIDER}\n"
        f"🛡️ <b>ACTIVE MANAGEMENT</b>\n"
        f"• Live MTM monitored every 5m for <code>+10% / +20% / +30%</code> milestones\n"
        f"• Trail activates at <code>+{TRAIL_ACTIVATE*100:.0f}%</code> | Time Stop: <code>{TIME_STOP_MIN}m</code> | Hard Exit: <code>{HARD_EXIT:%H:%M}</code>"
    )
    tags = "rocket" if is_up else "chart_with_downwards_trend"
    if not send_once(state, side_key, f"GJR2 {idx_code} {side} ENTRY", msg, "urgent", tags):
        return done("ERROR", "ALERT_NOT_SENT")

    trades.append({
        "id": f"{today.isoformat()}-{idx_code}-{side}",
        "index": idx_code,
        "trade_seq": trade_seq,
        "trade_tag": trade_tag,
        "lot_size": lot_sz,
        "date": today.isoformat(),
        "signal_ts": now.isoformat(timespec="seconds"),
        "side": side,
        "strike": strike,
        "expiry": exp.isoformat(),
        "instrument_key": leg["key"],
        "ltp_at_alert": leg["ltp"],
        "est_entry_px": est_entry_px,
        "bid": leg["bid"],
        "ask": leg["ask"],
        "spot": spot,
        "orb_hi": orb_hi,
        "orb_lo": orb_lo,
        "status": "OPEN",
        "milestones_hit": [],
        "max_mfe_pct": 0.0,
        "max_mae_pct": 0.0,
        "attempts": 0,
    })
    write_json(TRADES_FILE, trades)
    action = "BUY CALL" if is_up else "BUY PUT"
    done("SIGNAL", f"{trade_tag} {action} {strike} {side}")


# ==============================================================================
# LIVE PAPER POSITION TRACKER (MILESTONES, PEAK/WORST MTM & REAL-TIME EXITS)
# ==============================================================================
RESULT_FIELDS = [
    "id", "index", "trade_seq", "trade_tag", "date", "side", "strike", "expiry", "lot_size",
    "signal_ts", "entry_ts", "entry_px", "exit_ts", "exit_px", "exit_reason", "pnl_pts",
    "pnl_pct", "pnl_rs_per_lot", "mfe_pct", "mfe_rs_per_lot", "mae_pct", "mae_rs_per_lot",
    "minutes_held", "spot", "orb_hi", "orb_lo",
]


def evaluate_path(bars: list, signal_ts: datetime, lot_size: int, fallback_entry_px: float) -> Optional[dict]:
    entry_min = signal_ts.replace(second=0, microsecond=0) + timedelta(minutes=1)
    path = [b for b in bars if b.ts >= entry_min]
    if not path:
        return None

    slip = SLIPPAGE_PCT / 100.0
    entry_bar = path[0]
    entry_px = entry_bar.o * (1.0 + slip) if entry_bar.o > 0 else fallback_entry_px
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

    last_bar = path[-1]
    cur_px = last_bar.c
    cur_net = cur_px * (1.0 - slip)
    cur_pnl_pts = cur_net - entry_px - COST_POINTS
    cur_pnl_pct = (cur_pnl_pts / entry_px) * 100.0
    cur_pnl_rs = cur_pnl_pts * lot_size

    mfe_pct = ((peak - entry_px) / entry_px) * 100.0
    mfe_rs = (peak * (1.0 - slip) - entry_px - COST_POINTS) * lot_size
    mae_pct = ((min_low - entry_px) / entry_px) * 100.0
    mae_rs = (min_low * (1.0 - slip) - entry_px - COST_POINTS) * lot_size

    out = {
        "entry_ts": entry_bar.ts.isoformat(timespec="seconds"),
        "entry_px": round(entry_px, 2),
        "cur_px": round(cur_px, 2),
        "cur_pnl_pct": round(cur_pnl_pct, 2),
        "cur_pnl_rs": round(cur_pnl_rs, 0),
        "peak_px": round(peak, 2),
        "mfe_pct": round(mfe_pct, 2),
        "mfe_rs_per_lot": round(mfe_rs, 0),
        "mae_pct": round(mae_pct, 2),
        "mae_rs_per_lot": round(mae_rs, 0),
        "trail_on": trail_on,
        "closed": exit_px is not None,
    }

    if exit_px is not None:
        exit_net = exit_px * (1.0 - slip)
        pnl_pts = exit_net - entry_px - COST_POINTS
        out.update({
            "exit_ts": exit_ts.isoformat(timespec="seconds"),
            "exit_px": round(exit_net, 2),
            "exit_reason": reason,
            "pnl_pts": round(pnl_pts, 2),
            "pnl_pct": round((pnl_pts / entry_px) * 100.0, 2),
            "pnl_rs_per_lot": round(pnl_pts * lot_size, 0),
            "minutes_held": round((exit_ts - entry_bar.ts).total_seconds() / 60.0),
        })
    return out


def track_open_paper_trades(now: datetime, today: date) -> None:
    trades = read_json(TRADES_FILE, [])
    open_trades = [t for t in trades if t.get("status") == "OPEN"]
    if not open_trades:
        return

    changed = False
    for t in open_trades:
        idx_code = t.get("index", "NIFTY")
        trade_tag = t.get("trade_tag", "TRADE_1")
        lot_size = int(t.get("lot_size", INDICES.get(idx_code, {}).get("lot_size", 65)))
        tdate = date.fromisoformat(t["date"])
        if not t.get("instrument_key"):
            t["status"] = "NO_DATA"
            changed = True
            continue

        bars = fetch_option_bars(t["instrument_key"], tdate, today)
        if not bars:
            t["attempts"] = t.get("attempts", 0) + 1
            if tdate < today and t["attempts"] >= 3:
                t["status"] = "NO_DATA"
            changed = True
            continue

        ev = evaluate_path(bars, datetime.fromisoformat(t["signal_ts"]), lot_size, fnum(t.get("est_entry_px", t.get("ltp_at_alert"))))
        if ev is None:
            continue

        t["max_mfe_pct"] = max(fnum(t.get("max_mfe_pct")), ev["mfe_pct"])
        t["max_mae_pct"] = min(fnum(t.get("max_mae_pct")), ev["mae_pct"])
        t.setdefault("milestones_hit", [])
        changed = True

        for m in MILESTONES:
            if m not in t["milestones_hit"] and ev["mfe_pct"] >= m:
                t["milestones_hit"].append(m)
                trail_note = "🔄 <i>Trailing Stop ACTIVE (+35% reached)</i>" if ev["trail_on"] else "🛡️ <i>SL still at -25% (Trail activates at +35%)</i>"
                ms_msg = (
                    f"🎯 <b>GJR2 {idx_code} | +{m}% TARGET DONE!</b>\n"
                    f"📌 <b><code>{idx_code} {t['strike']:,} {t['side']}</code></b> (<code>{trade_tag}</code>)\n"
                    f"{DIVIDER}\n"
                    f"• <b>Entry Fill:</b> <code>₹{ev['entry_px']:.2f}</code>\n"
                    f"• <b>Peak Reached:</b> <code>₹{ev['peak_px']:.2f}</code> (<b><code>+{ev['mfe_pct']:.1f}%</code></b> | <code>₹{ev['mfe_rs_per_lot']:+.0f}/lot</code>)\n"
                    f"• <b>Current LTP:</b> <code>₹{ev['cur_px']:.2f}</code> (<code>{ev['cur_pnl_pct']:+.1f}%</code> | <code>₹{ev['cur_pnl_rs']:+.0f}/lot</code>)\n"
                    f"{trail_note}"
                )
                notify(f"GJR2 {idx_code}: +{m}% TARGET", ms_msg, priority="high", tags="dart")

        if ev["closed"]:
            t.update(ev)
            t["status"] = "CLOSED"
            append_csv(RESULTS_FILE, RESULT_FIELDS, t)

            win = ev["pnl_pct"] >= 0
            badge = "🟢 PROFIT EXIT" if win else "🔴 LOSS EXIT"
            reason_label = {
                "STOP_LOSS": "🛑 HARD STOP LOSS (-25%)",
                "TRAIL_STOP": "💰 TRAILING STOP HIT",
                "TIME_STOP": "⏱️ 60-MIN TIME STOP",
                "HARD_EXIT": "🔔 15:15 INTRADAY EXIT",
            }.get(ev["exit_reason"], ev["exit_reason"])

            exit_msg = (
                f"{badge} | <b>GJR2 {idx_code} PAPER CLOSED</b>\n"
                f"🎯 <b><code>{idx_code} {t['strike']:,} {t['side']}</code></b> (<code>{trade_tag}</code>)\n"
                f"{DIVIDER}\n"
                f"• <b>Exit Trigger:</b> {reason_label}\n"
                f"• <b>Entry → Exit:</b> <code>₹{ev['entry_px']:.2f}</code> → <code>₹{ev['exit_px']:.2f}</code> (<code>{ev['minutes_held']}m</code>)\n"
                f"• <b>Realized P&amp;L:</b> <b><code>{ev['pnl_pct']:+.1f}%</code></b> (<b><code>₹{ev['pnl_rs_per_lot']:+.0f}/lot</code></b>)\n"
                f"{DIVIDER}\n"
                f"📈 <b>Max Profit Peak (MFE):</b> <code>+{ev['mfe_pct']:.1f}%</code> (<code>₹{ev['mfe_rs_per_lot']:+.0f}/lot</code>)\n"
                f"📉 <b>Max Drawdown (MAE):</b> <code>{ev['mae_pct']:.1f}%</code> (<code>₹{ev['mae_rs_per_lot']:+.0f}/lot</code>)"
            )
            notify(f"GJR2 {idx_code} CLOSED ({ev['pnl_pct']:+.1f}%)", exit_msg, priority="high", tags="checkered_flag")
            log(f"[{idx_code}] {trade_tag} closed: {ev['exit_reason']} {ev['pnl_pct']:+.1f}%")

    if changed:
        write_json(TRADES_FILE, trades)


def send_evening_report(state: dict, now: datetime, today: date) -> None:
    if now.time() < EVENING_REPORT_TIME:
        return
    rep_key = f"GJR2_EVENING_REPORT_{today.isoformat()}"
    if rep_key in state["sent"]:
        return

    trades = read_json(TRADES_FILE, [])
    today_trades = [t for t in trades if t.get("date") == today.isoformat()]
    all_closed = [t for t in trades if t.get("status") == "CLOSED"]

    lines = [
        f"📊 <b>GJR2 BREAKOUT | EVENING PAPER REPORT</b>",
        f"📅 <code>{today:%d %b %Y}</code> · <code>{now:%H:%M} IST</code>",
        DIVIDER,
    ]

    if not today_trades:
        lines.append("😴 <b>Today's Trades:</b> <code>0 signals</code> (Filters stayed selective)")
    else:
        day_rs = 0.0
        for t in today_trades:
            idx = t.get("index", "NIFTY")
            tag = t.get("trade_tag", "TRADE_1")
            if t.get("status") == "CLOSED":
                pnl_rs = fnum(t.get("pnl_rs_per_lot"))
                day_rs += pnl_rs
                ic = "🟢" if fnum(t.get("pnl_pct")) >= 0 else "🔴"
                lines.extend([
                    f"{ic} <b>{idx} <code>{t['strike']:,} {t['side']}</code></b> (<code>{tag}</code>) — <code>{t['exit_reason']}</code>",
                    f"   • Fill: <code>₹{t['entry_px']}</code> → <code>₹{t['exit_px']}</code> | Net: <b><code>{t['pnl_pct']:+.1f}%</code></b> (<code>₹{pnl_rs:+,.0f}</code>)",
                    f"   • Peak MFE: <code>+{t['mfe_pct']:.1f}%</code> (<code>₹{t['mfe_rs_per_lot']:+,.0f}</code>) | Worst MAE: <code>{t['mae_pct']:.1f}%</code> (<code>₹{t['mae_rs_per_lot']:+,.0f}</code>)",
                ])
            else:
                lines.append(f"⏳ <b>{idx} <code>{t['strike']:,} {t['side']}</code></b> (<code>{tag}</code>) — Status: <code>{t.get('status')}</code>")
        lines.append(f"\n💵 <b>Today's Net Paper P&amp;L:</b> <b><code>₹{day_rs:+,.0f}</code></b>")

    if all_closed:
        tot_trades = len(all_closed)
        wins = sum(1 for t in all_closed if fnum(t.get("pnl_pct")) > 0)
        tot_rs = sum(fnum(t.get("pnl_rs_per_lot")) for t in all_closed)
        avg_mfe = sum(fnum(t.get("mfe_pct")) for t in all_closed) / tot_trades
        avg_mae = sum(fnum(t.get("mae_pct")) for t in all_closed) / tot_trades

        t1_closed = [t for t in all_closed if int(t.get("trade_seq", 1)) == 1]
        t2_closed = [t for t in all_closed if int(t.get("trade_seq", 1)) >= 2]
        t1_rs = sum(fnum(t.get("pnl_rs_per_lot")) for t in t1_closed)
        t2_rs = sum(fnum(t.get("pnl_rs_per_lot")) for t in t2_closed)

        lines.extend([
            DIVIDER,
            f"🏆 <b>CUMULATIVE PAPER TRACK RECORD ({tot_trades} Trades)</b>",
            f"• <b>Win Rate:</b> <code>{wins}/{tot_trades}</code> (<code>{wins/tot_trades*100:.0f}%</code>)",
            f"• <b>Total Net P&amp;L:</b> <b><code>₹{tot_rs:+,.0f}</code></b>",
            f"• <b>Split (Trade #1 vs #2):</b> <code>₹{t1_rs:+,.0f}</code> ({len(t1_closed)}) | <code>₹{t2_rs:+,.0f}</code> ({len(t2_closed)})",
            f"• <b>Avg Peak MFE / Worst MAE:</b> <code>+{avg_mfe:.1f}%</code> / <code>{avg_mae:.1f}%</code>",
        ])

    send_once(state, rep_key, "GJR2 EVENING REPORT", "\n".join(lines), priority="default", tags="bar_chart")


# ==============================================================================
# MAIN
# ==============================================================================
def run_all() -> None:
    now = datetime.now(IST)
    today = now.date()
    cur_t = now.time()
    log(f"GJR2 multi-index engine at {now:%Y-%m-%d %H:%M:%S} IST")

    holidays = get_nse_holidays()
    if today.weekday() >= 5 or today in holidays:
        log("Market closed (weekend/holiday).")
        return
    if not (MARKET_OPEN <= cur_t <= MARKET_CLOSE):
        log("Outside market hours.")
        return

    state = load_state(today.isoformat())

    # 1. Scan new breakout entries during 10:20 - 14:15 IST (up to 1 CE + 1 PE per index)
    if SCAN_START <= cur_t <= SCAN_END:
        for idx_code, cfg in INDICES.items():
            scan_index_entry(idx_code, cfg, state, now, today)
    else:
        log(f"Outside entry scan window ({SCAN_START:%H:%M}-{SCAN_END:%H:%M} IST).")

    # 2. Track open paper trades every 5 mins (milestones + real-time SL/Trail/Time/15:15 exits)
    track_open_paper_trades(now, today)

    # 3. Send consolidated evening paper report after 15:20 IST
    send_evening_report(state, now, today)


def main() -> int:
    if not UPSTOX_TOKEN or not NTFY_TOPIC:
        print("Missing UPSTOX_ACCESS_TOKEN or NTFY_TOPIC environment variable.", file=sys.stderr)
        return 1
    try:
        run_all()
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
