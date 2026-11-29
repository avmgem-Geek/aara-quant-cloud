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
# 1. DUAL ALERT SENDER (NTFY + TELEGRAM) & PERSISTENT STATE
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
# 2. UPSTOX EXPIRY, NSE HOLIDAYS & 28-DAY CYCLE ENGINE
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

def next_or_same_trading_day(d: date, holidays: set[date]) -> date:
    cur = d
    while cur.weekday() >= 5 or cur in holidays:
        cur += timedelta(days=1)
    return cur

def get_active_monthly_expiries(today: date, holidays: set[date]):
    """Scans non-expired Nifty contracts on Upstox and returns (Current Monthly, Next Monthly)."""
    r = requests.get(
        f"{BASE_URL}/v2/option/contract",
        headers=HEADERS,
        params={"instrument_key": NIFTY_KEY},
        timeout=20,
    )
    r.raise_for_status()
    contracts = r.json().get("data", [])

    valid_expiries = sorted({
        date.fromisoformat(c["expiry"])
        for c in contracts
        if c.get("expiry") and date.fromisoformat(c["expiry"]) >= today
    })

    weekly_false = sorted({
        date.fromisoformat(c["expiry"])
        for c in contracts
        if c.get("expiry") and date.fromisoformat(c["expiry"]) >= today and c.get("weekly") is False
    })

    if weekly_false:
        monthly_list = weekly_false
    else:
        by_ym = {}
        for exp in valid_expiries:
            by_ym[(exp.year, exp.month)] = exp
        monthly_list = sorted(by_ym.values())

    cur_idx = 0
    for idx, m_exp in enumerate(monthly_list):
        if today <= prev_trading_day(m_exp, holidays):
            cur_idx = idx
            break

    cur_monthly = monthly_list[cur_idx]
    next_monthly = monthly_list[cur_idx + 1] if (cur_idx + 1) < len(monthly_list) else (cur_monthly + timedelta(days=28))
    return cur_monthly, next_monthly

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

def round_100(val: float) -> int:
    return int(round(val / 100.0) * 100)

def build_textbook_message(
    label: str,
    start_day: date,
    cur_monthly: date,
    next_monthly: date,
    t1_exit: date,
    raw_spot: float,
    anchor: int,
    day_num: int,
    is_w2_redeploy: bool,
) -> str:
    ce_sell_3 = round_100(anchor * 1.03)
    pe_sell_3 = round_100(anchor * 0.97)
    ce_buy_5 = round_100(anchor * 1.05)
    pe_buy_5 = round_100(anchor * 0.95)

    trig_up_375 = round_100(anchor * 1.0375)
    trig_dn_375 = round_100(anchor * 0.9625)
    cal_up_45 = round_100(anchor * 1.045)
    cal_dn_45 = round_100(anchor * 0.955)

    lines = [
        f"*{label}*",
        f"Trade Start: {start_day.strftime('%d.%m.%Y')} (Day {day_num}) | T-1 Exit: {t1_exit.strftime('%d.%m.%Y')}",
        f"Sell Expiry (Current): {cur_monthly.strftime('%d.%m.%Y')}",
        f"Buy Expiry (Next): {next_monthly.strftime('%d.%m.%Y')}",
        f"10:00 AM Spot: {raw_spot:.2f} | Rounded Anchor: *{anchor}*",
        "",
        "*1. ENTRY LEGS (DIAGONAL)*",
        f"• SELL 3.0%: *{ce_sell_3} CE* & *{pe_sell_3} PE* ({cur_monthly.strftime('%d-%b')})",
        f"• BUY 5.0%: *{ce_buy_5} CE* & *{pe_buy_5} PE* ({next_monthly.strftime('%d-%b')})",
    ]

    if not is_w2_redeploy:
        lines.extend([
            "",
            "*2. WEEK-1 MANDATORY BREACH & EXIT (3.00%)*",
            f"• 3.00% Breach Levels: Up {anchor * 1.03:.1f} (*{ce_sell_3} CE*) | Down {anchor * 0.97:.1f} (*{pe_sell_3} PE*)",
            "  (If W1 hits 3.00% -> Mandatory Exit & Redeploy fresh W2 Textbook)",
            "",
            "*3. W2-W4 ADJUSTMENT ROADMAP (ON 3.75% BREACH)*",
            f"• 3.75% Breach Spot: Up {anchor * 1.0375:.1f} (*{trig_up_375} CE*) | Down {anchor * 0.9625:.1f} (*{trig_dn_375} PE*)",
            f"• Instant 4.50% True Calendar: *{cal_up_45} CE* (Up) / *{cal_dn_45} PE* (Down)",
        ])
    else:
        lines.extend([
            "",
            "*2. W2-W4 3.75% BREACH & 4.50% TRUE CALENDAR LEGS*",
            f"• 3.75% Breach Spot: Up {anchor * 1.0375:.1f} (*{trig_up_375} CE*) | Down {anchor * 0.9625:.1f} (*{trig_dn_375} PE*)",
            f"• Instant 4.50% True Calendar: *{cal_up_45} CE* (Up) / *{cal_dn_45} PE* (Down)",
        ])

    return "\n".join(lines)

def resolve_argon_cycle(cur_monthly: date, next_monthly: date, today: date, holidays: set[date]) -> dict:
    """
    Trade Start Day is 27 calendar days (4 trading weeks: Wed -> Tue) before Current Monthly Expiry
    (e.g., Expiry 29.12.2026 -> Trade Start 02.12.2026, Exit T-1 28.12.2026), always a 28-day inclusive cycle.
    """
    t1_exit = prev_trading_day(cur_monthly, holidays)
    raw_start = cur_monthly - timedelta(days=27)
    cycle_start = next_or_same_trading_day(raw_start, holidays)

    if today < cycle_start:
        return {
            "active": False,
            "cycle_start": cycle_start,
            "cur_monthly": cur_monthly,
            "next_monthly": next_monthly,
            "t1_exit": t1_exit,
        }

    trading_days = []
    cur = cycle_start
    while cur <= today:
        if cur.weekday() < 5 and cur not in holidays:
            trading_days.append(cur)
        cur += timedelta(days=1)

    start_day = trading_days[0]
    raw_10am = None
    anchor_spot = None
    day_num = 0
    latest_spot = None
    is_w2_redeploy = False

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
                raw_10am = px_10am
                anchor_spot = round_100(px_10am)
                day_num = 1
            else:
                start_day = d
                day_num = 1
                break
        else:
            day_num += 1

        # Week 1 (Days 1..5): 3.00% breach triggers mandatory exit & fresh W2 redeployment next trading day
        if not is_w2_redeploy and anchor_spot is not None and day_num <= 5:
            up_300 = ((max_hi - anchor_spot) / anchor_spot) * 100.0 >= 3.00
            dn_300 = ((anchor_spot - min_lo) / anchor_spot) * 100.0 >= 3.00
            if (up_300 or dn_300) and d < today:
                anchor_spot = None
                raw_10am = None
                day_num = 0
                is_w2_redeploy = True

    return {
        "active": True,
        "start_day": start_day,
        "cur_monthly": cur_monthly,
        "next_monthly": next_monthly,
        "t1_exit": t1_exit,
        "raw_10am": raw_10am,
        "anchor_spot": anchor_spot,
        "day_num": day_num,
        "is_w1": (not is_w2_redeploy) and (day_num <= 5),
        "is_w2_redeploy": is_w2_redeploy,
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
        print("Outside NSE market hours (09:15 - 15:30 IST).")
        return

    state = load_state(today.isoformat())
    cur_monthly, next_monthly = get_active_monthly_expiries(today, holidays)
    info = resolve_argon_cycle(cur_monthly, next_monthly, today, holidays)

    if not info["active"]:
        print(f"Waiting for 28-day cycle start on {info['cycle_start']} (Expiry: {cur_monthly}).")
        return

    anchor = info["anchor_spot"]
    spot = info["latest_spot"]
    if anchor is None or spot is None:
        print("Waiting for 10:00 AM IST Anchor Spot lock.")
        return

    # 1. COMPLETE TEXTBOOK ALERT AT 10:00 AM ON ENTRY DAY (OR FRESH W2 REDEPLOY DAY)
    if info["day_num"] == 1 and cur_t >= dtime(10, 0):
        tb_label = (
            "WEEK-2 REDEPLOYMENT TEXTBOOK (FRESH ANCHOR)"
            if info["is_w2_redeploy"]
            else "ARGON D35 ENTRY TEXTBOOK (28-DAY CYCLE)"
        )
        tb_key = "W2_REDEPLOY_TEXTBOOK" if info["is_w2_redeploy"] else "W1_ENTRY_TEXTBOOK"
        tb_msg = build_textbook_message(
            label=tb_label,
            start_day=info["start_day"],
            cur_monthly=info["cur_monthly"],
            next_monthly=info["next_monthly"],
            t1_exit=info["t1_exit"],
            raw_spot=info["raw_10am"],
            anchor=anchor,
            day_num=info["day_num"],
            is_w2_redeploy=info["is_w2_redeploy"],
        )
        send_argon_alert(state, tb_key, tb_msg, priority="high", tags="book")

    # 2. INTRADAY BREACH & ADJUSTMENT MONITORING (AFTER 09:20 IST)
    move_pct = ((spot - anchor) / anchor) * 100.0
    abs_move = abs(move_pct)
    side = "UPSIDE (CE)" if move_pct > 0 else "DOWNSIDE (PE)"

    if cur_t >= dtime(9, 20):
        if info["is_w1"]:
            # Week 1: Mandatory Exit at 3.00% Breach
            if abs_move >= 3.00:
                msg = (
                    f"WEEK-1 3.00% BREACH — MANDATORY EXIT!\n"
                    f"Live Spot: {spot:.1f} ({move_pct:+.2f}% from Anchor {anchor}) [{side}]\n"
                    f"Action: Close all 4 Argon legs immediately. Fresh Week-2 Textbook will generate at 10:00 AM on redeployment."
                )
                send_argon_alert(state, "W1_MANDATORY_EXIT_300", msg, priority="urgent", tags="rotating_light")

        else:
            # Weeks 2, 3 & 4: Immediate 3.75% Breach -> Adjust Breached Side & Initiate Fresh 4.50% True Calendar
            if abs_move >= 3.75:
                opt_type = "CE" if move_pct > 0 else "PE"
                breached_3pct_stk = round_100(anchor * (1.03 if move_pct > 0 else 0.97))
                cal_45_stk = round_100(anchor * (1.045 if move_pct > 0 else 0.955))
                cur_exp_str = info["cur_monthly"].strftime("%d-%b")
                nxt_exp_str = info["next_monthly"].strftime("%d-%b")

                msg = (
                    f"W2-W4 3.75% BREACH — ADJUST & INITIATE 4.50% TRUE CALENDAR!\n"
                    f"Live Spot: {spot:.1f} ({move_pct:+.2f}% from Anchor {anchor}) [{side}]\n"
                    f"1. Adjust Breached 3.0% Leg: *{breached_3pct_stk} {opt_type}* ({cur_exp_str})\n"
                    f"2. Initiate Fresh 4.50% True Calendar Now:\n"
                    f"   • SELL *{cal_45_stk} {opt_type}* ({cur_exp_str})\n"
                    f"   • BUY *{cal_45_stk} {opt_type}* ({nxt_exp_str})"
                )
                send_argon_alert(state, "W2_BREACH_375_CAL45", msg, priority="urgent", tags="shield")

    # 3. MANDATORY T-1 SQUARE-OFF ALERT
    if today == info["t1_exit"] and cur_t >= dtime(14, 45):
        msg = (
            f"MANDATORY T-1 EXIT TODAY ({info['t1_exit'].strftime('%d.%m.%Y')})!\n"
            f"Expiry is tomorrow ({info['cur_monthly'].strftime('%d.%m.%Y')}). Square off all open Argon legs between 15:10 - 15:25 IST."
        )
        send_argon_alert(state, "T1_MANDATORY_EXIT", msg, priority="urgent", tags="alarm_clock")

if __name__ == "__main__":
    run_argon()
