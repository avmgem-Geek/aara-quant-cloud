import os
import json
from datetime import datetime, date, time as dtime, timedelta
from zoneinfo import ZoneInfo
import numpy as np
import requests

IST = ZoneInfo("Asia/Kolkata")
BASE_URL = "https://api.upstox.com"
NIFTY_KEY = "NSE_INDEX|Nifty 50"

UPSTOX_TOKEN = os.environ["UPSTOX_ACCESS_TOKEN"].strip()
NTFY_TOPIC = os.environ["NTFY_TOPIC"].strip()
TG_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
STATE_FILE = "gjr_state.json"

HEADERS = {
    "Accept": "application/json",
    "Authorization": f"Bearer {UPSTOX_TOKEN}",
}

# ==============================================================================
# 1. DUAL ALERT SENDER (NTFY + TELEGRAM) & STATE DEDUPLICATION
# ==============================================================================

def load_state(today_str: str) -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("date") == today_str:
                return data
        except Exception:
            pass
    return {"date": today_str, "sent": []}

def save_state(state: dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)

def send_telegram(title: str, message: str):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TG_CHAT_ID,
        "text": f"*{title}*\n{message}",
        "parse_mode": "Markdown",
    }
    try:
        r = requests.post(url, json=payload, timeout=15)
        print(f"[GJR2 BREAKOUT] Telegram status={r.status_code}")
    except Exception as e:
        print(f"[GJR2 BREAKOUT] Telegram error: {e}")

def send_gjr_alert(state: dict, alert_key: str, message: str, priority: str = "urgent", tags: str = "rocket"):
    if alert_key in state["sent"]:
        print(f"[GJR2 BREAKOUT] Already sent today: {alert_key}")
        return

    ntfy_ok = False
    try:
        resp = requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": "GJR2 BREAKOUT", "Priority": priority, "Tags": tags},
            timeout=15,
        )
        print(f"[GJR2 BREAKOUT] ntfy {alert_key} | status={resp.status_code}")
        ntfy_ok = resp.status_code in (200, 201, 202)
    except Exception as e:
        print(f"[GJR2 BREAKOUT] ntfy error: {e}")

    send_telegram("GJR2 BREAKOUT", message)

    if ntfy_ok or (TG_BOT_TOKEN and TG_CHAT_ID):
        state["sent"].append(alert_key)
        save_state(state)

# ==============================================================================
# 2. UPSTOX MARKET DATA & GJR-GARCH VOLATILITY ENGINE
# ==============================================================================

def get_nse_holidays() -> set[date]:
    r = requests.get(f"{BASE_URL}/v2/market/holidays", headers=HEADERS, timeout=15)
    holidays = set()
    if r.status_code == 200:
        for item in r.json().get("data", []):
            closed = item.get("closed_exchanges", [])
            if "NSE" in closed or "NFO" in closed:
                try:
                    holidays.add(date.fromisoformat(item["date"]))
                except Exception:
                    pass
    return holidays

def get_front_expiry(today: date) -> date:
    r = requests.get(
        f"{BASE_URL}/v2/option/contract",
        headers=HEADERS,
        params={"instrument_key": NIFTY_KEY},
        timeout=20,
    )
    r.raise_for_status()
    contracts = r.json().get("data", [])
    expiries = sorted({date.fromisoformat(c["expiry"]) for c in contracts if c.get("expiry")})
    return next((e for e in expiries if e >= today), expiries[-1])

def compute_gjr_vol_forecast(today: date) -> float:
    encoded_key = "NSE_INDEX%7CNifty%2050"
    from_dt = (today - timedelta(days=400)).isoformat()
    to_dt = (today - timedelta(days=1)).isoformat()
    url = f"{BASE_URL}/v3/historical-candle/{encoded_key}/days/1/{to_dt}/{from_dt}"
    r = requests.get(url, headers=HEADERS, timeout=20)
    if r.status_code != 200:
        return 0.14
    candles = list(reversed(r.json().get("data", {}).get("candles", [])))
    closes = np.array([float(c[4]) for c in candles], dtype=float)
    if len(closes) < 50:
        return 0.14
    rets = np.diff(np.log(closes))
    omega, alpha, gamma, beta = 2.5e-6, 0.04, 0.12, 0.86
    s2 = float(np.var(rets))
    for ret in rets:
        ind = 1.0 if ret < 0 else 0.0
        s2 = omega + (alpha + gamma * ind) * (ret * ret) + beta * s2
    return float(np.sqrt(252.0 * s2))

def fetch_todays_1m_candles() -> list:
    encoded_key = "NSE_INDEX%7CNifty%2050"
    url = f"{BASE_URL}/v3/historical-candle/intraday/{encoded_key}/minutes/1"
    r = requests.get(url, headers=HEADERS, timeout=20)
    if r.status_code != 200:
        return []
    return list(reversed(r.json().get("data", {}).get("candles", [])))

def fetch_option_chain(expiry_dt: date) -> list:
    url = f"{BASE_URL}/v2/option/chain"
    params = {"instrument_key": NIFTY_KEY, "expiry_date": expiry_dt.isoformat()}
    r = requests.get(url, headers=HEADERS, params=params, timeout=20)
    if r.status_code != 200:
        return []
    return r.json().get("data", [])

# ==============================================================================
# 3. MAIN GJR2 BREAKOUT SCANNER (10:20 - 13:00 IST)
# ==============================================================================

def run_gjr():
    now = datetime.now(IST)
    today = now.date()
    cur_t = now.time()

    holidays = get_nse_holidays()
    if today.weekday() >= 5 or today in holidays:
        print("Market closed (weekend/holiday).")
        return

    if cur_t < dtime(10, 20) or cur_t > dtime(13, 0):
        print("Outside GJR2 breakout window (10:20 - 13:00 IST).")
        return

    candles = fetch_todays_1m_candles()
    if not candles:
        return

    spot = float(candles[-1][4])
    orb_candles = [
        c for c in candles
        if datetime.fromisoformat(c[0]).astimezone(IST).time() <= dtime(10, 15)
    ]
    if not orb_candles:
        return

    orb_hi = max(float(c[2]) for c in orb_candles)
    orb_lo = min(float(c[3]) for c in orb_candles)

    front_exp = get_front_expiry(today)
    chain = fetch_option_chain(front_exp)
    if not chain:
        return

    atm_strike = int(round(spot / 100.0) * 100)
    atm_iv = None
    net_gex = 0.0
    ltp_map = {}

    for row in chain:
        stk = row.get("strike_price")
        ce = row.get("call_options", {})
        pe = row.get("put_options", {})
        ce_md = ce.get("market_data", {})
        pe_md = pe.get("market_data", {})
        ce_gk = ce.get("option_greeks", {})
        pe_gk = pe.get("option_greeks", {})

        ltp_map[(stk, "CE")] = float(ce_md.get("ltp") or 0.0)
        ltp_map[(stk, "PE")] = float(pe_md.get("ltp") or 0.0)

        if stk == atm_strike:
            c_iv = float(ce_gk.get("iv") or 0.0)
            p_iv = float(pe_gk.get("iv") or 0.0)
            if c_iv > 0 and p_iv > 0:
                atm_iv = ((c_iv + p_iv) / 2.0) / 100.0

        net_gex += float(ce_gk.get("gamma") or 0.0) * float(ce_md.get("oi") or 0.0) * 65 * (spot ** 2)
        net_gex -= float(pe_gk.get("gamma") or 0.0) * float(pe_md.get("oi") or 0.0) * 65 * (spot ** 2)

    gjr_vol = compute_gjr_vol_forecast(today)
    print(f"Spot: {spot:.1f} | ORB: [{orb_lo:.1f}, {orb_hi:.1f}] | GJR Vol: {gjr_vol*100:.2f}% vs IV: {(atm_iv or 0)*100:.2f}% | Net GEX: {net_gex:,.0f}")

    if atm_iv is None or gjr_vol < 0.95 * atm_iv or net_gex >= 0:
        return

    state = load_state(today.isoformat())

    if spot > orb_hi * 1.001:
        buy_stk = atm_strike - 100
        ltp = ltp_map.get((buy_stk, "CE"), 0.0)
        msg = (
            f"BUY CALL SIGNAL: {buy_stk} CE ({front_exp})\n"
            f"Spot {spot:.1f} broke 10:15 ORB High ({orb_hi:.1f}) | Neg GEX | GJR Vol {gjr_vol*100:.1f}%\n"
            f"Entry ~Rs {ltp:.1f} | SL: -25% | Time Stop: +60 mins | Trail: +35% | Hard Exit: 15:15 IST."
        )
        send_gjr_alert(state, "GJR2_CE_BUY", msg, priority="urgent", tags="rocket")

    elif spot < orb_lo * 0.999:
        buy_stk = atm_strike + 100
        ltp = ltp_map.get((buy_stk, "PE"), 0.0)
        msg = (
            f"BUY PUT SIGNAL: {buy_stk} PE ({front_exp})\n"
            f"Spot {spot:.1f} broke 10:15 ORB Low ({orb_lo:.1f}) | Neg GEX | GJR Vol {gjr_vol*100:.1f}%\n"
            f"Entry ~Rs {ltp:.1f} | SL: -25% | Time Stop: +60 mins | Trail: +35% | Hard Exit: 15:15 IST."
        )
        send_gjr_alert(state, "GJR2_PE_BUY", msg, priority="urgent", tags="chart_with_downwards_trend")

if __name__ == "__main__":
    run_gjr()
