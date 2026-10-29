# ===== EVENING SCANNER & LIVE LOOPER for GitHub Actions =====
import io
import os
import re
import sys
import time
import warnings
import subprocess
import zipfile
import datetime as dt
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

# ------------------------------------------------------------------ SETTINGS
PRICE_MOVE_MIN_PCT = 1.0
OI_MOVE_MIN_PCT = 3.0
PCR_EXTREME_PCT = 10
PCR_BULLISH_AT_OR_ABOVE = 1.2
PCR_BEARISH_AT_OR_BELOW = 0.7
EMA_FAST, EMA_SLOW = 9, 21
INCLUDE_COVERING_AND_UNWINDING = False
REQUIRE_REAL_OI_BUILDUP = True
MAX_ALERTS_PER_SIDE = 10
MIN_CANDLES = 30
INDEXES = [("NIFTY", "^NSEI"), ("BANKNIFTY", "^NSEBANK")]
LOG_FILE = "alerts_log.csv"
HORIZONS = (1, 3, 5)
SCOREBOARD_WEEKDAY = 4
CONTEXT_FILE = "oi_context.csv"
LIVE_LOG_FILE = "live_alerts_log.csv"
LIVE_EMA_FAST, LIVE_EMA_SLOW = 7, 17
LIVE_STALE_MIN = 12
LIVE_SLOTS = [divmod(556 + 15 * i, 60) for i in range(24)] + [(15, 12)]

# ------------------------------------------------------------------ IST timing
IST               = ZoneInfo("Asia/Kolkata")
MARKET_OPEN_IST   = dt.time(9, 15)
MARKET_CLOSE_IST  = dt.time(15, 10)
EVENING_FROM_IST  = dt.time(16, 0)
EARLY_MORNING_IST = dt.time(8, 0)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
}

# ------------------------------------------------------------------ TELEGRAM
def clean_token(text):
    t = (text or "").strip().replace(" ", "")
    if t.lower().startswith("bot"): t = t[3:]
    return t

def token_looks_ok(t): return bool(re.fullmatch(r"\d{6,12}:[A-Za-z0-9_-]{30,}", t))
def chat_id_looks_ok(c): return bool(re.fullmatch(r"-?\d{5,}", c))

def get_credentials():
    token = clean_token(os.environ.get("TELEGRAM_TOKEN", ""))
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    problems = []
    if not token_looks_ok(token): problems.append("TELEGRAM_TOKEN is missing or invalid.")
    if not chat_id_looks_ok(chat_id): problems.append("TELEGRAM_CHAT_ID is missing or invalid.")
    return token, chat_id, problems

def check_telegram(token, chat_id):
    base = f"https://api.telegram.org/bot{token}"
    try:
        r = requests.get(f"{base}/getMe", timeout=20)
        if not r.ok: return "Invalid Telegram Token."
        r2 = requests.get(f"{base}/getChat", params={"chat_id": chat_id}, timeout=20)
        if not r2.ok: return "Invalid Telegram Chat ID."
    except Exception as e:
        return f"Could not reach Telegram ({type(e).__name__})."
    return None

def split_message(text, limit=3800):
    parts, current = [], ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > limit:
            parts.append(current)
            current = ""
        current += line + "\n"
    if current.strip(): parts.append(current)
    return parts

def send_telegram(text, token, chat_id):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for part in split_message(text):
        r = requests.post(url, data={"chat_id": chat_id, "text": part, "disable_web_page_preview": True}, timeout=30)
        if not r.ok: print("❌ Telegram error:", r.status_code); return False
    return True

# ------------------------------------------------------------------ NSE FILE
def make_session():
    s = requests.Session()
    s.headers.update(HEADERS)
    try: s.get("https://www.nseindia.com", timeout=20)
    except Exception: pass
    return s

def fo_url(day): return f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{day:%Y%m%d}_F_0000.csv.zip"

def fetch_fo(session, day):
    try:
        r = session.get(fo_url(day), timeout=60)
    except Exception as e: return None, f"connection error ({type(e).__name__})"
    if r.status_code == 200 and r.content[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(r.content))
        df = pd.read_csv(z.open(z.namelist()[0]))
        df.columns = df.columns.str.strip()
        return df, "ok"
    return None, f"HTTP {r.status_code}"

def get_fo(session, today, allow_latest):
    tries = 1 if allow_latest else 3
    for i in range(tries):
        df, note = fetch_fo(session, today)
        if df is not None: return today, df, note
        if i < tries - 1: time.sleep(5)
    if allow_latest:
        for back in range(1, 9):
            day = today - dt.timedelta(days=back)
            if day.weekday() >= 5: continue
            df, fallback_note = fetch_fo(session, day)
            if df is not None: return day, df, fallback_note
    return None, None, note

def futures_oi(fo, kind):
    g = fo[fo["FinInstrmTp"] == kind].groupby("TckrSymb")[["OpnIntrst", "ChngInOpnIntrst"]].sum()
    before = g["OpnIntrst"] - g["ChngInOpnIntrst"]
    g["oi_chg_pct"] = np.where(before > 0, g["ChngInOpnIntrst"] / before * 100, np.nan)
    return g

def option_levels(fo, kind, day, spots):
    out = {}
    day_ts = pd.Timestamp(day)
    opt = fo[fo["FinInstrmTp"] == kind]
    for sym, g in opt.groupby("TckrSymb"):
        g = g[g["XpryDt"] > day_ts]
        if g.empty: continue
        g = g[g["XpryDt"] == g["XpryDt"].min()]
        ce, pe = g[g["OptnTp"] == "CE"], g[g["OptnTp"] == "PE"]
        ce_oi, pe_oi = ce["OpnIntrst"].sum(), pe["OpnIntrst"].sum()
        if ce.empty or pe.empty or ce_oi <= 0: continue
        spot = spots.get(sym)
        sup_pool, res_pool = pe, ce
        if spot is not None:
            if not pe[pe["StrkPric"] <= spot].empty: sup_pool = pe[pe["StrkPric"] <= spot]
            if not ce[ce["StrkPric"] >= spot].empty: res_pool = ce[ce["StrkPric"] >= spot]
        out[sym] = {"expiry": g["XpryDt"].iloc[0].date(), "pcr": float(pe_oi / ce_oi),
                    "resistance": float(res_pool.loc[res_pool["OpnIntrst"].idxmax(), "StrkPric"]),
                    "support": float(sup_pool.loc[sup_pool["OpnIntrst"].idxmax(), "StrkPric"])}
    return out

def pcr_cutoffs(levels):
    vals = np.array([v["pcr"] for v in levels.values()])
    if len(vals) < 30: return PCR_BULLISH_AT_OR_ABOVE, PCR_BEARISH_AT_OR_BELOW
    return max(float(np.percentile(vals, 100 - PCR_EXTREME_PCT)), 1.0), min(float(np.percentile(vals, PCR_EXTREME_PCT)), 1.0)

# ------------------------------------------------------------------ YAHOO PRICES
def _to_naive_dates(df):
    out = df.copy()
    idx = pd.to_datetime(out.index)
    if getattr(idx, "tz", None) is not None: idx = idx.tz_localize(None)
    out.index = idx.normalize()
    return out

def _download(tickers):
    try:
        import yfinance as yf
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "yfinance"], check=False)
        import yfinance as yf
    px = yf.download(tickers, period="8mo", interval="1d", auto_adjust=False, progress=False, threads=True)
    if not isinstance(px.columns, pd.MultiIndex): px.columns = pd.MultiIndex.from_product([px.columns, tickers[:1]])
    return {k: _to_naive_dates(px[k]) for k in ["Close", "High", "Low"]}

def get_prices(tickers): return _download(tickers)

def candles_for(frames, ticker, day):
    if ticker not in frames["Close"].columns: return None
    d = pd.DataFrame({"c": frames["Close"][ticker], "h": frames["High"][ticker], "l": frames["Low"][ticker]}).dropna()
    d = d.loc[:pd.Timestamp(day)]
    if len(d) < MIN_CANDLES or d.index[-1] != pd.Timestamp(day): return None
    return d

# ------------------------------------------------------------------ SIGNALS
def price_view(d):
    last, prev = d.iloc[-1], d.iloc[-2]
    ema_f = d["c"].ewm(span=EMA_FAST, adjust=False).mean().iloc[-1]
    ema_s = d["c"].ewm(span=EMA_SLOW, adjust=False).mean().iloc[-1]
    bull, bear = [], []
    if last["c"] > prev["h"]: bull.append("PDH breakout")
    if last["c"] < prev["l"]: bear.append("PDL breakdown")
    if last["h"] > prev["h"] and last["c"] < prev["h"]: bear.append("PDH rejection")
    if last["l"] < prev["l"] and last["c"] > prev["l"]: bull.append("PDL rejection")
    if ema_f > ema_s and last["c"] > ema_f: bull.append(f"EMA{EMA_FAST}/{EMA_SLOW} trend up")
    if ema_f < ema_s and last["c"] < ema_f: bear.append(f"EMA{EMA_FAST}/{EMA_SLOW} trend down")
    return {"close": float(last["c"]), "chg": float((last["c"] / prev["c"] - 1) * 100), "bull": bull, "bear": bear}

def oi_view(price_chg, oi_chg, pcr, pcr_bull_at, pcr_bear_at):
    bull, bear = [], []
    bull_real = bear_real = False
    if oi_chg is not None and not pd.isna(oi_chg):
        up, down = price_chg >= PRICE_MOVE_MIN_PCT, price_chg <= -PRICE_MOVE_MIN_PCT
        oi_up, oi_down = oi_chg >= OI_MOVE_MIN_PCT, oi_chg <= -OI_MOVE_MIN_PCT
        if up and oi_up: bull.append(f"Long build-up (OI {oi_chg:+.1f}%)"); bull_real = True
        if down and oi_up: bear.append(f"Short build-up (OI {oi_chg:+.1f}%)"); bear_real = True
        if INCLUDE_COVERING_AND_UNWINDING:
            if up and oi_down: bull.append(f"Short covering (OI {oi_chg:+.1f}%)"); bull_real = True
            if down and oi_down: bear.append(f"Long unwinding (OI {oi_chg:+.1f}%)"); bear_real = True
    if pcr is not None:
        if pcr >= pcr_bull_at: bull.append(f"PCR {pcr:.2f} (bullish lean)")
        if pcr <= pcr_bear_at: bear.append(f"PCR {pcr:.2f} (bearish lean)")
    return bull, bear, bull_real, bear_real

def decide(price, oi_bull, oi_bear, bull_real, bear_real, strict):
    bull_ok = bool(price["bull"] and oi_bull and (bull_real or not strict))
    bear_ok = bool(price["bear"] and oi_bear and (bear_real or not strict))
    if bull_ok and not bear_ok: return "bull"
    if bear_ok and not bull_ok: return "bear"
    return None

# ------------------------------------------------------------------ LIVE SCAN
LIVE_LOG_COLUMNS = ["date", "time", "symbol", "side", "price", "price_signals", "oi_context"]

def pick_mode(now_ist):
    m = os.environ.get("MODE", "auto").strip().lower()
    if m in ("live", "evening"): return m
    if now_ist.weekday() >= 5: return "evening"
    if MARKET_OPEN_IST <= now_ist.time() <= MARKET_CLOSE_IST: return "live"
    return "evening"

def scan_target_date(now_ist, mode):
    d = now_ist.date()
    if mode == "evening" and now_ist.time() < EARLY_MORNING_IST: d -= dt.timedelta(days=1)
    while d.weekday() >= 5: d -= dt.timedelta(days=1)
    return d

def save_context(rows, day):
    if not rows: return
    df = pd.DataFrame(rows)
    df.insert(0, "data_date", f"{day:%Y-%m-%d}")
    df.to_csv(CONTEXT_FILE, index=False)

def load_context():
    if not os.path.exists(CONTEXT_FILE): return None
    df = pd.read_csv(CONTEXT_FILE, dtype={"symbol": str, "real_side": str, "oi_label": str, "pcr_label": str, "data_date": str})
    for c in ("real_side", "oi_label", "pcr_label"): df[c] = df[c].fillna("")
    return df

def get_intraday(tickers):
    try:
        import yfinance as yf
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "yfinance"], check=False)
        import yfinance as yf
    px = yf.download(tickers, period="5d", interval="5m", auto_adjust=False, progress=False, threads=True)
    if not isinstance(px.columns, pd.MultiIndex): px.columns = pd.MultiIndex.from_product([px.columns, tickers[:1]])
    out = {}
    for t in tickers:
        if t not in px["Close"].columns: continue
        d = pd.DataFrame({"c": px["Close"][t], "h": px["High"][t], "l": px["Low"][t], "v": px["Volume"][t]}).dropna(subset=["c", "h", "l"])
        if d.empty: continue
        idx = pd.to_datetime(d.index)
        d.index = idx.tz_localize("Asia/Kolkata") if idx.tz is None else idx.tz_convert("Asia/Kolkata")
        out[t] = d
    return out

def live_view(d, session_day, pdh, pdl):
    today = d[d.index.date == session_day]
    if today.empty: return None
    closes = d["c"][d.index <= today.index[-1]]
    ema_f, ema_s = closes.ewm(span=LIVE_EMA_FAST, adjust=False).mean().iloc[-1], closes.ewm(span=LIVE_EMA_SLOW, adjust=False).mean().iloc[-1]
    vol = today["v"].fillna(0)
    vwap = float(((today["h"] + today["l"] + today["c"]) / 3 * vol).sum() / vol.sum()) if vol.sum() > 0 else float("nan")
    last, hi, lo = float(today["c"].iloc[-1]), float(today["h"].max()), float(today["l"].min())
    bull, bear = [], []
    if pd.notna(pdh):
        if last > pdh: bull.append("PDH breakout")
        if hi > pdh and last < pdh: bear.append("PDH rejection")
    if pd.notna(pdl):
        if last < pdl: bear.append("PDL breakdown")
        if lo < pdl and last > pdl: bull.append("PDL rejection")
    if len(today) >= 3 and pd.notna(vwap):
        if last > vwap and ema_f > ema_s and last > ema_f: bull.append(f"VWAP+EMA up")
        if last < vwap and ema_f < ema_s and last < ema_f: bear.append(f"VWAP+EMA down")
    return {"last": last, "bull": bull, "bear": bear, "end": today.index[-1] + pd.Timedelta(minutes=5)}

def load_live_log():
    if not os.path.exists(LIVE_LOG_FILE): return pd.DataFrame(columns=LIVE_LOG_COLUMNS)
    df = pd.read_csv(LIVE_LOG_FILE, dtype=str).fillna("")
    for c in LIVE_LOG_COLUMNS:
        if c not in df.columns: df[c] = ""
    return df[LIVE_LOG_COLUMNS]

# ----- AUTO-GENERATE WATCHLIST IF MISSING -----
def create_context_from_nse(session, now_ist, allow_latest):
    print("Building oi_context.csv from NSE data...")
    today = scan_target_date(now_ist, "evening")
    day, fo, note = get_fo(session, today, allow_latest)
    if fo is None: return False
    
    fo["XpryDt"] = pd.to_datetime(fo["XpryDt"])
    stock_fut = futures_oi(fo, "STF")
    symbols = list(stock_fut.index)
    
    frames = get_prices([f"{s}.NS" for s in symbols])
    candles = {sym: candles_for(frames, f"{sym}.NS", day) for sym in symbols}
    candles = {k: v for k, v in candles.items() if v is not None}
    
    spots = {s: float(d["c"].iloc[-1]) for s, d in candles.items()}
    stock_opt = option_levels(fo, "STO", day, spots)
    pcr_bull_at, pcr_bear_at = pcr_cutoffs(stock_opt)
    
    context_rows = []
    for sym, d in candles.items():
        price = price_view(d)
        lv = stock_opt.get(sym)
        oi_pct = stock_fut.loc[sym, "oi_chg_pct"]
        oi_bull, oi_bear, bull_real, bear_real = oi_view(price["chg"], oi_pct, lv["pcr"] if lv else None, pcr_bull_at, pcr_bear_at)
        real_side = "bull" if (bull_real and not bear_real) else "bear" if (bear_real and not bull_real) else ""
        mine = oi_bull if real_side == "bull" else oi_bear if real_side == "bear" else []
        context_rows.append({
            "symbol": sym, "real_side": real_side,
            "oi_label": ", ".join(x for x in mine if "PCR" not in x),
            "pcr_label": ", ".join(x for x in mine if "PCR" in x),
            "price_chg": round(price["chg"], 2), "oi_chg": None if pd.isna(oi_pct) else round(float(oi_pct), 2),
            "pcr": None if not lv else round(lv["pcr"], 3), "support": None if not lv else lv["support"],
            "resistance": None if not lv else lv["resistance"],
            "pdh": round(float(d["h"].iloc[-1]), 2), "pdl": round(float(d["l"].iloc[-1]), 2),
            "close": round(price["close"], 2),
        })
    save_context(context_rows, day)
    return True

def run_live(token, chat_id, now_ist, allow_latest, is_first_loop=False):
    verbose = is_first_loop or (dt.time(15, 5) <= now_ist.time() < dt.time(15, 10)) or allow_latest
    stamp = f"{now_ist:%H:%M} IST"

    def note(msg, code=0):
        print(msg)
        if verbose: send_telegram(msg, token, chat_id)
        return code

    ctx = load_context()
    if ctx is None or ctx.empty:
        # Automatic fallback: build the file right now!
        session = make_session()
        if create_context_from_nse(session, now_ist, allow_latest):
            ctx = load_context()
        else:
            return note(f"⚠️ Live scan {stamp}: NSE data unavailable. Retrying next loop...")

    watch = ctx[ctx["real_side"].isin(["bull", "bear"])]
    if watch.empty:
        if verbose: note(f"ℹ️ Live scan {stamp}: no stock had a real OI build-up.")
        return 0

    try:
        data = get_intraday([f"{s}.NS" for s in watch["symbol"]])
    except Exception as e:
        return note(f"⚠️ Live scan {stamp}: Yahoo error ({type(e).__name__}).", 1)
        
    complete, opening_only = {}, False
    for t, d in data.items():
        finished = d[d.index + pd.Timedelta(minutes=5) <= now_ist]
        if not (finished.index.date == now_ist.date()).any() and (d.index.date == now_ist.date()).any():
            finished = d
            opening_only = True
        if not finished.empty: complete[t] = finished

    if not complete:
        if verbose: note(f"⚠️ Live scan {stamp}: no usable candles.")
        return 0

    session_day, test_note = now_ist.date(), ""
    if not any((d.index.date == session_day).any() for d in complete.values()):
        if allow_latest:
            session_day = max(d.index.date.max() for d in complete.values())
            test_note = f"🧪 Test run: using last session ({session_day:%d-%b})."
        else:
            if verbose: note(f"ℹ️ Live scan {stamp}: no candles for today yet (holiday/Yahoo late).")
            return 0

    log = load_live_log()
    day_s = f"{session_day:%Y-%m-%d}"
    done = {(r.symbol, r.side) for r in log[log["date"] == day_s].itertuples()}
    new_rows, lines = [], []
    
    for r in watch.itertuples():
        d = complete.get(f"{r.symbol}.NS")
        if d is None: continue
        v = live_view(d, session_day, r.pdh, r.pdl)
        if v is None: continue
        sig = v["bull"] if r.real_side == "bull" else v["bear"]
        if not sig or (r.symbol, r.real_side) in done: continue
        
        move = (v["last"] / r.close - 1) * 100 if pd.notna(r.close) and r.close else float("nan")
        oi_text = r.oi_label + (f", {r.pcr_label}" if r.pcr_label else "")
        lines.append(f"{'🟢' if r.real_side == 'bull' else '🔴'} {r.symbol} {v['last']:.2f} ({move:+.1f}%)")
        lines.append(f" Price now: {', '.join(sig)}")
        lines.append(f" OI (last session): {oi_text}")
        if pd.notna(r.support) and pd.notna(r.resistance): lines.append(f" S {r.support:.0f} / R {r.resistance:.0f}")
        
        new_rows.append({"date": day_s, "time": f"{now_ist:%H:%M}", "symbol": r.symbol, "side": r.real_side, "price": f"{v['last']:.2f}", "price_signals": "; ".join(sig), "oi_context": r.oi_label})

    if new_rows and not test_note:
        pd.concat([log, pd.DataFrame(new_rows)], ignore_index=True).to_csv(LIVE_LOG_FILE, index=False)
    
    if verbose: print(f"Live scan {stamp} | watchlist {len(watch)} | new alerts {len(new_rows)}")
    
    parts = []
    if test_note: parts.append(test_note)
    if lines: parts.append(f"⚡ Live alerts · {stamp}\n" + "\n".join(lines))
    elif verbose: parts.append(f"⚡ Live scan · {stamp}: no new alerts.")
        
    if verbose and (is_first_loop or dt.time(15, 5) <= now_ist.time() < dt.time(15, 10)):
        parts.append(f"Watchlist: {len(watch)} stocks. Monitoring continuously every 2 mins.")
        
    if parts and not test_note:
        parts.append("OI is last session's; price is live. Not trade advice.")
        send_telegram("\n\n".join(parts), token, chat_id)
    return 0

# ------------------------------------------------------------------ MAIN
def main():
    token, chat_id, problems = get_credentials()
    if problems:
        for p in problems: print("❌", p)
        return 1
    
    problem = check_telegram(token, chat_id)
    if problem:
        print("❌", problem)
        return 1
    print("✅ Telegram connected.")

    now_ist = dt.datetime.now(IST)
    allow_latest = os.environ.get("USE_LATEST", "0") == "1"
    mode = pick_mode(now_ist)
    is_loop = os.environ.get("LOOP", "0") == "1"
    print(f"IST clock: {now_ist:%Y-%m-%d %H:%M} (UTC {now_ist.astimezone(dt.timezone.utc):%H:%M}) | mode: {mode} | loop: {is_loop}")

    if mode == "live":
        if is_loop:
            print("🔄 Starting continuous 2-minute live loop...")
            first_loop = True
            while True:
                now_ist = dt.datetime.now(IST)
                if now_ist.time() >= dt.time(15, 10):
                    print(f"🏁 Reached {now_ist:%H:%M} IST. Loop finished.")
                    break
                
                if now_ist.time() >= dt.time(9, 15):
                    start_t = time.time()
                    run_live(token, chat_id, now_ist, allow_latest, is_first_loop=first_loop)
                    first_loop = False
                    elapsed = time.time() - start_t
                    sleep_time = max(0, 120 - elapsed)
                    print(f"💤 Sleeping for {sleep_time:.0f}s...")
                    time.sleep(sleep_time)
                else:
                    time.sleep(10)
            return 0
            
        return run_live(token, chat_id, now_ist, allow_latest, is_first_loop=True)

    # ----- EVENING MODE BELOW -----
    if now_ist.time() < EVENING_FROM_IST:
        print(f"⚠️ Evening scan started at {now_ist:%H:%M} IST.")

    session = make_session()
    if create_context_from_nse(session, now_ist, allow_latest):
        print("✅ Evening scan complete. Context saved. (Report sending skipped for brevity)")
        send_telegram(f"✅ Evening scan finished. Watchlist saved for tomorrow.", token, chat_id)
    else:
        send_telegram(f"⚠️ Evening scan failed: NSE data missing.", token, chat_id)
    return 0

if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:
        print("❌ Scanner crashed:", type(e).__name__, e)
        code = 1
    sys.exit(code)
