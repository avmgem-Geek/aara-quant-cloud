import os
import json
from datetime import datetime, date, time as dtime, timedelta
from zoneinfo import ZoneInfo
import requests

IST = ZoneInfo("Asia/Kolkata")
BASE_URL = "https://api.upstox.com"
NIFTY_KEY = "NSE_INDEX|Nifty 50"

UPSTOX_TOKEN = os.environ["UPSTOX_ACCESS_TOKEN"].strip()
NTFY_TOPIC = os.environ["NTFY_TOPIC"].strip()
TG_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
STATE_FILE = "argon_state.json"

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
        print(f"[ARGON D35] Telegram status={r.status_code}")
    except Exception as e:
        print(f"[ARGON D35] Telegram error: {e}")

def send_argon_alert(state: dict, alert_key: str, message: str, priority: str = "high", tags: str = "shield"):
    if alert_key in state["sent"]:
        print(f"[ARGON D35] Already sent today: {alert_key}")
        return

    ntfy_ok = False
    try:
        resp = requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": "ARGON D35", "Priority": priority, "Tags": tags},
            timeout=15,
        )
        print(f"[ARGON D35] ntfy {alert_key} | status={resp.status_code}")
        ntfy_ok = resp.status_code in (200, 201, 202)
    except Exception as e:
        print(f"[ARGON D35] ntfy error: {e}")

    send_telegram("ARGON D35", message)

    if ntfy_ok or (TG_BOT_TOKEN and TG_CHAT_ID):
        state["sent"].append(alert_key)
        save_state(state)

# ==============================================================================
# 2. UPSTOX AUTO-CALCULATION (HOLIDAYS, EXPIRY, T-1 & 10:00 AM ANCHOR SPOT)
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

def prev_trading_day(d: date, holidays: set[date]) -> date:
    cur = d - timedelta(days=1)
    while cur.weekday() >= 5 or cur in holidays:
        cur -= timedelta(days=1)
    return cur

def next_trading_day(d: date, holidays: set[date]) -> date:
    cur = d + timedelta(days=1)
    while cur.weekday() >= 5 or cur in holidays:
        cur += timedelta(days=1)
    return cur

def get_monthly_expiries(today: date, holidays: set[date]):
    r = requests.get(
        f"{BASE_URL}/v2/option/contract",
        headers=HEADERS,
        params={"instrument_key": NIFTY_KEY},
        timeout=20,
    )
    r.raise_for_status()
    contracts = r.json().get("data", [])

    all_expiries = sorted({date.fromisoformat(c["expiry"]) for c in contracts if c.get("expiry")})
    weekly_false = sorted({date.fromisoformat(c["expiry"]) for c in contracts if c.get("expiry") and c.get("weekly") is False})

    if weekly_false:
        monthly_list = weekly_false
    else:
        by_ym = {}
        for exp in all_expiries:
            by_ym[(exp.year, exp.month)] = exp
        monthly_list = sorted(by_ym.values())

    active_monthly = None
    prev_monthly = None
    for idx, m_exp in enumerate(monthly_list):
        if today <= prev_trading_day(m_exp, holidays):
            active_monthly = m_exp
            if idx > 0:
                prev_monthly = monthly_list[idx - 1]
            break

    if active_monthly is None:
        active_monthly = monthly_list[-1]

    if prev_monthly is None:
        approx_prev = active_monthly - timedelta(days=28)
        while approx_prev.weekday() >= 5 or approx_prev in holidays:
            approx_prev -= timedelta(days=1)
        prev_monthly = approx_prev

    return prev_monthly, active_monthly

def fetch_1m_candles(target_day: date, today: date) -> list:
    encoded_key = "NSE_INDEX%7CNifty%2050"
    if target_day == today:
        url = f"{BASE_URL}/v3/historical-candle/intraday/{encoded_key}/minutes/1"
    else:
        ds = target_day.isoformat()
        url = f"{BASE_URL}/v3/historical-candle/{encoded_key}/minutes/1/{ds}/{ds}"

    r = requests.get(url, headers=HEADERS, timeout=20)
    if r.status_code != 200:
        return []
    candles = r.json().get("data", {}).get("candles", [])
    return list(reversed(candles))

def analyze_day_candles(candles: list):
    anchor_px = None
    max_hi = -1.0
    min_lo = 1e9
    latest_px = None
    for c in candles:
        ts = datetime.fromisoformat(c[0]).astimezone(IST)
        t = ts.time()
        hi, lo, cl = float(c[2]), float(c[3]), float(c[4])
        latest_px = cl
        if t <= dtime(10, 0):
            anchor_px = cl
        if t >= dtime(9, 20):
            max_hi = max(max_hi, hi)
            min_lo = min(min_lo, lo)
    return anchor_px, max_hi, min_lo, latest_px

def resolve_argon_state(prev_monthly: date, active_monthly: date, today: date, holidays: set[date]) -> dict:
    t1_exit = prev_trading_day(active_monthly, holidays)
    cycle_start = next_trading_day(prev_monthly, holidays)

    trading_days = []
    cur = cycle_start
    while cur <= today:
        if cur.weekday() < 5 and cur not in holidays:
            trading_days.append(cur)
        cur += timedelta(days=1)
    if not trading_days:
        trading_days = [today]

    start_day = trading_days[0]
    anchor_spot = None
    day_num = 0
    latest_spot = None

    for d in trading_days:
        candles = fetch_1m_candles(d, today)
        if not candles:
            continue
        px_10am, max_hi, min_lo, last_cl = analyze_day_candles(candles)
        if last_cl is not None:
            latest_spot = last_cl

        if anchor_spot is None:
            if px_10am is not None:
                start_day = d
                anchor_spot = round(px_10am / 100.0) * 100.0
                day_num = 1
            else:
                start_day = d
                day_num = 1
                break
        else:
            day_num += 1

        if d < today and anchor_spot is not None and day_num <= 5:
            up_hit = ((max_hi - anchor_spot) / anchor_spot) * 100.0 >= 3.00
            dn_hit = ((anchor_spot - min_lo) / anchor_spot) * 100.0 >= 3.00
            if up_hit or dn_hit:
                anchor_spot = None
                day_num = 0

    return {
        "start_day": start_day,
        "expiry_day": active_monthly,
        "t1_exit": t1_exit,
        "anchor_spot": anchor_spot,
        "day_num": day_num,
        "is_week1": day_num <= 5,
        "latest_spot": latest_spot,
    }

# ==============================================================================
# 3. MAIN ARGON D35 SCANNER
# ==============================================================================

def run_argon():
    now = datetime.now(IST)
    today = now.date()
    cur_t = now.time()

    holidays = get_nse_holidays()
    if today.weekday() >= 5 or today in holidays:
        print("Market closed (weekend/holiday).")
        return
    if cur_t < dtime(9, 15) or cur_t > dtime(15, 32):
        print("Outside market hours (09:15 - 15:30 IST).")
        return

    state = load_state(today.isoformat())
    prev_m, active_m = get_monthly_expiries(today, holidays)
    info = resolve_argon_state(prev_m, active_m, today, holidays)

    anchor = info["anchor_spot"]
    spot = info["latest_spot"]
    if anchor is None or spot is None:
        print("Waiting for 10:00 AM IST Anchor Spot lock.")
        return

    if cur_t >= dtime(10, 0):
        ce_short = int(round((anchor * 1.03) / 100.0) * 100)
        pe_short = int(round((anchor * 0.97) / 100.0) * 100)
        ce_wing = int(round((anchor * 1.05) / 100.0) * 100)
        pe_wing = int(round((anchor * 0.95) / 100.0) * 100)
        cal_up = int(round((anchor * 1.045) / 100.0) * 100)
        cal_dn = int(round((anchor * 0.955) / 100.0) * 100)
        phase = "Week 1 (3.00% Cut)" if info["is_week1"] else "Week 2+ (4.5% Calendar)"

        msg = (
            f"Trade Start: {info['start_day']} (Day {info['day_num']} | {phase})\n"
            f"Expiry: {info['expiry_day']} | T-1 Exit: {info['t1_exit']}\n"
            f"Anchor Spot: {anchor:.0f} | Live Spot: {spot:.1f}\n"
            f"Primary Legs: Sell {ce_short} CE & {pe_short} PE | Buy {ce_wing} CE & {pe_wing} PE\n"
            f"4.5% Cal Levels: {cal_up} CE (Up) / {cal_dn} PE (Down)"
        )
        send_argon_alert(state, "DAILY_LEVELS", msg, priority="default", tags="compass")

    move_pct = ((spot - anchor) / anchor) * 100.0
    abs_move = abs(move_pct)
    side = "UPSIDE (CE)" if move_pct > 0 else "DOWNSIDE (PE)"

    if cur_t >= dtime(9, 20):
        if info["is_week1"] and abs_move >= 3.00:
            msg = (
                f"WEEK-1 3.00% BREACH!\n"
                f"Spot: {spot:.1f} ({move_pct:+.2f}% from Anchor {anchor:.0f}) [{side}]\n"
                f"Action: Close all 4 Argon legs now & redeploy fresh 3%/5% tomorrow at 10:00 AM."
            )
            send_argon_alert(state, "W1_3PCT_CUT", msg, priority="urgent", tags="rotating_light")

        if not info["is_week1"] and abs_move >= 3.00:
            cal_stk = int(round((anchor * (1.045 if move_pct > 0 else 0.955)) / 100.0) * 100)
            opt_type = "CE" if move_pct > 0 else "PE"
            msg = (
                f"4.5% TRUE CALENDAR TRIGGER!\n"
                f"Spot: {spot:.1f} ({move_pct:+.2f}% from Anchor {anchor:.0f})\n"
                f"Action: Sell {cal_stk} {opt_type} ({info['expiry_day']}) & Buy {cal_stk} {opt_type} (Next Month)."
            )
            send_argon_alert(state, "W2_CALENDAR_45", msg, priority="urgent", tags="shield")

    if today == info["t1_exit"] and cur_t >= dtime(14, 45):
        msg = (
            f"MANDATORY T-1 SQUARE-OFF TODAY!\n"
            f"Expiry is tomorrow ({info['expiry_day']}). Close all Argon & Calendar legs between 15:10 - 15:25 IST."
        )
        send_argon_alert(state, "T1_EXIT_CLOSE", msg, priority="urgent", tags="alarm_clock")

if __name__ == "__main__":
    run_argon()
