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
    if t.lower().startswith("bot"):
        t = t[3:]
    return t

def token_looks_ok(t):
    return bool(re.fullmatch(r"\d{6,12}:[A-Za-z0-9_-]{30,}", t))

def chat_id_looks_ok(c):
    return bool(re.fullmatch(r"-?\d{5,}", c))

def get_credentials():
    token = clean_token(os.environ.get("TELEGRAM_TOKEN", ""))
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    problems = []
    if not token_looks_ok(token):
        problems.append("TELEGRAM_TOKEN is missing or invalid.")
    if not chat_id_looks_ok(chat_id):
        problems.append("TELEGRAM_CHAT_ID is missing or invalid.")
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
    if current.strip():
        parts.append(current)
    return parts

def send_telegram(text, token, chat_id):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for part in split_message(text):
        r = requests.post(url, data={"chat_id": chat_id, "text": part, "disable_web_page_preview": True}, timeout=30)
        if not r.ok:
            print("❌ Telegram error:", r.status_code, r.text[:200])
            return False
    return True

# ------------------------------------------------------------------ NSE FILE
def make_session():
    s = requests.Session()
    s.headers.update(HEADERS)
    try: s.get("https://www.nseindia.com", timeout=20)
    except Exception: pass
    return s

def fo_url(day):
    return f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{day:%Y%m%d}_F_0000.csv.zip"

def fetch_fo(session, day):
    try:
        r = session.get(fo_url(day), timeout=60)
    except Exception as e:
        return None, f"connection error ({type(e).__name__})"
    if r.status_code == 200 and r.content[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(r.content))
        df = pd.read_csv(z.open(z.namelist()[0]))
        df.columns = df.columns.str.strip()
        return df, "ok"
    return None, f"HTTP {r.status_code}"

def get_fo(session, today, allow_latest):
    tries = 1 if allow_latest else int(os.environ.get("WAIT_TRIES", "4"))
    pause = int(os.environ.get("WAIT_SECONDS", "600"))
    note = "not tried"
    for i in range(tries):
        df, note = fetch_fo(session, today)
        if df is not None: return today, df, note
        if i < tries - 1: time.sleep(pause)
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
        out[sym] = {
            "expiry": g["XpryDt"].iloc[0].date(),
            "pcr": float(pe_oi / ce_oi),
            "resistance": float(res_pool.loc[res_pool["OpnIntrst"].idxmax(), "StrkPric"]),
            "support": float(sup_pool.loc[sup_pool["OpnIntrst"].idxmax(), "StrkPric"]),
        }
    return out

def pcr_cutoffs(levels):
    vals = np.array([v["pcr"] for v in levels.values()])
    if len(vals) < 30: return PCR_BULLISH_AT_OR_ABOVE, PCR_BEARISH_AT_OR_BELOW
    top = float(np.percentile(vals, 100 - PCR_EXTREME_PCT))
    bottom = float(np.percentile(vals, PCR_EXTREME_PCT))
    return max(top, 1.0), min(bottom, 1.0)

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

def get_prices(tickers):
    frames = _download(tickers)
    def good(fr):
        return [t for t in tickers if t in fr["Close"].columns and fr["Close"][t].notna().sum() >= MIN_CANDLES]
    missing = [t for t in tickers if t not in good(frames)]
    if missing and len(missing) < len(tickers):
        try:
            retry = _download(missing)
            frames = {k: frames[k].combine_first(retry[k]) for k in frames}
        except Exception: pass
    return frames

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

# ------------------------------------------------------------------ MESSAGE
def fmt_levels(lv): return f"S {lv['support']:.0f} / R {lv['resistance']:.0f}"

def build_message(day, scanned, total, ups, downs, bulls, bears, index_blocks, expiry_warning):
    lines = [
        "📊 Daily OI + price scan",
        f"NSE data as of {day:%d-%b-%Y} · scanned {scanned} of {total} F&O stocks",
        f"Breadth: {ups} up / {downs} down",
        ("Rule: a price signal AND a real OI build-up must agree." if REQUIRE_REAL_OI_BUILDUP else "Rule: a price signal AND an OI signal must agree."),
    ]
    if expiry_warning: lines.append("⚠️ Some contracts expired on this date, so OI changes can look distorted.")
    lines += ["", "🧭 INDEX SNAPSHOT"] + index_blocks
    for title, rows in (("🟢 BULLISH", bulls), ("🔴 BEARISH", bears)):
        shown = rows[:MAX_ALERTS_PER_SIDE]
        head = f"{title} ({len(rows)})"
        if len(rows) > len(shown): head = f"{title} ({len(rows)}, showing the top {len(shown)})"
        lines += ["", head]
        if not rows: lines.append("None today.")
        for i, r in enumerate(shown, 1):
            lines.append(f"{i}. {r['sym']} {r['close']:.2f} ({r['chg']:+.1f}%)")
            lines.append(f" Price: {', '.join(r['price_labels'])}")
            lines.append(f" OI: {', '.join(r['oi_labels'])}")
            if r["levels_raw"]: lines.append(f" {fmt_levels(r['levels_raw'])}")
    lines += ["", "S = biggest put-OI strike at/below the price, R = biggest call-OI strike at/above it.", "A screening aid, not trade advice."]
    return "\n".join(lines)

# ------------------------------------------------------------------ RESULTS TRACKER
LOG_COLUMNS = ["date", "symbol", "side", "strict", "close", "price_signals", "oi_signals"] + [f"ret_{k}d" for k in HORIZONS] + [f"nifty_{k}d" for k in HORIZONS]

def load_log():
    if not os.path.exists(LOG_FILE): return pd.DataFrame(columns=LOG_COLUMNS)
    df = pd.read_csv(LOG_FILE, dtype={"date": str, "symbol": str, "side": str, "price_signals": str, "oi_signals": str})
    for c in LOG_COLUMNS:
        if c not in df.columns: df[c] = np.nan
    df["strict"] = df["strict"].astype(str).str.strip().str.lower().isin(["true", "1"])
    return df[LOG_COLUMNS]

def add_todays_alerts(log, day, rows):
    day_s = f"{day:%Y-%m-%d}"
    log = log[log["date"] != day_s]
    if not rows: return log.reset_index(drop=True)
    new = pd.DataFrame(rows).reindex(columns=LOG_COLUMNS)
    if log.empty: return new.reset_index(drop=True)
    return pd.concat([log, new], ignore_index=True)

def closes_upto(frames, ticker, cut):
    if ticker not in frames["Close"].columns: return pd.Series(dtype=float)
    return frames["Close"][ticker].dropna().loc[:cut]

def forward_return(series, d0, k):
    if len(series) == 0 or d0 not in series.index: return np.nan
    pos = series.index.get_loc(d0)
    if pos + k >= len(series): return np.nan
    return float((series.iloc[pos + k] / series.iloc[pos] - 1) * 100)

def fill_outcomes(log, frames, day):
    cut = pd.Timestamp(day)
    nifty = closes_upto(frames, INDEXES[0][1], cut)
    cache = {}
    log = log.copy()
    for i in log.index:
        d0, sym = pd.Timestamp(log.at[i, "date"]), log.at[i, "symbol"]
        for k in HORIZONS:
            if pd.notna(log.at[i, f"ret_{k}d"]): continue
            if sym not in cache: cache[sym] = closes_upto(frames, f"{sym}.NS", cut)
            r = forward_return(cache[sym], d0, k)
            if pd.isna(r): continue
            log.at[i, f"ret_{k}d"] = r
            log.at[i, f"nifty_{k}d"] = forward_return(nifty, d0, k)
    return log

def stats_for(df, side, k):
    sub = df[df["side"] == side]
    ret, bench = pd.to_numeric(sub[f"ret_{k}d"], errors="coerce"), pd.to_numeric(sub[f"nifty_{k}d"], errors="coerce")
    have = ret.notna()
    if not have.any(): return None
    sign = 1 if side == "bull" else -1
    moved, excess = sign * ret[have], sign * (ret[have] - bench[have])
    return {"n": int(have.sum()), "hit": float((moved > 0).mean() * 100), "avg": float(moved.mean()), "excess": float(excess.mean()) if excess.notna().any() else None}

def build_scoreboard(log):
    strict_on = REQUIRE_REAL_OI_BUILDUP
    sent = log[log["strict"]] if strict_on else log
    first = log["date"].min() if len(log) else "-"
    lines = ["📈 Results scoreboard", f"{len(log)} alerts logged since {first}.", ""]
    for side, label in (("bull", "🟢 Bullish"), ("bear", "🔴 Bearish")):
        lines.append(label)
        for k in HORIZONS:
            s = stats_for(sent, side, k)
            if s is None: lines.append(f" {k}d: no results yet"); continue
            vs = "" if s["excess"] is None else f" · vs Nifty {s['excess']:+.1f}%"
            lines.append(f" {k}d: {s['n']} alerts · hit {s['hit']:.0f}% · avg {s['avg']:+.1f}%{vs}")
    return "\n".join(lines)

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
    enough = len(today) >= 3
    bull, bear = [], []
    if pd.notna(pdh):
        if last > pdh: bull.append("PDH breakout")
        if hi > pdh and last < pdh: bear.append("PDH rejection")
    if pd.notna(pdl):
        if last < pdl: bear.append("PDL breakdown")
        if lo < pdl and last > pdl: bull.append("PDL rejection")
    if enough and pd.notna(vwap):
        if last > vwap and ema_f > ema_s and last > ema_f: bull.append(f"VWAP+EMA up")
        if last < vwap and ema_f < ema_s and last < ema_f: bear.append(f"VWAP+EMA down")
    return {"last": last, "bull": bull, "bear": bear, "end": today.index[-1] + pd.Timedelta(minutes=5)}

def load_live_log():
    if not os.path.exists(LIVE_LOG_FILE): return pd.DataFrame(columns=LIVE_LOG_COLUMNS)
    df = pd.read_csv(LIVE_LOG_FILE, dtype=str).fillna("")
    for c in LIVE_LOG_COLUMNS:
        if c not in df.columns: df[c] = ""
    return df[LIVE_LOG_COLUMNS]

# UPDATED run_live to support LOOP mode without spamming
def run_live(token, chat_id, now_ist, allow_latest, is_first_loop=False, is_loop=False):
    verbose = is_first_loop or (dt.time(15, 5) <= now_ist.time() < dt.time(15, 10)) or allow_latest
    stamp = f"{now_ist:%H:%M} IST"

    def note(msg, code=0):
        print(msg)
        if verbose: send_telegram(msg, token, chat_id)
        return code

    ctx = load_context()
    if ctx is None or ctx.empty:
        return note("ℹ️ Live scan: no OI picture saved yet. Run evening mode first.")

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
    
    if verbose:
        print(f"Live scan {stamp} | watchlist {len(watch)} | new alerts {len(new_rows)}")
    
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

    def stop(msg, code):
        print(msg)
        send_telegram(msg, token, chat_id)
        return code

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
                    run_live(token, chat_id, now_ist, allow_latest, is_first_loop=first_loop, is_loop=True)
                    first_loop = False
                    
                    elapsed = time.time() - start_t
                    sleep_time = max(0, 120 - elapsed) # Sleep remainder of 2 minutes
                    print(f"💤 Sleeping for {sleep_time:.0f}s...")
                    time.sleep(sleep_time)
                else:
                    time.sleep(10)
            return 0
            
        return run_live(token, chat_id, now_ist, allow_latest, is_loop=False)

    # ----- EVENING MODE BELOW -----
    if now_ist.time() < EVENING_FROM_IST:
        print(f"⚠️ Evening scan started at {now_ist:%H:%M} IST — before market closes.")

    today = scan_target_date(now_ist, mode)
    print("Step 1/4: getting NSE's F&O file...")
    session = make_session()
    day, fo, note = get_fo(session, today, allow_latest)
    if fo is None:
        if note.startswith(("HTTP 403", "HTTP 401", "HTTP 429", "connection")):
            return stop(f"⚠️ Could not get NSE file ({note}). NSE may be blocking.", 1)
        return stop(f"ℹ️ No NSE F&O file for {today:%d-%b-%Y} ({note}). Skipped.", 0)
        
    needed = ["FinInstrmTp", "TckrSymb", "XpryDt", "StrkPric", "OptnTp", "OpnIntrst", "ChngInOpnIntrst"]
    missing = [c for c in needed if c not in fo.columns]
    if missing: return stop(f"⚠️ NSE changed file layout (missing {missing}).", 1)
    
    fo["XpryDt"] = pd.to_datetime(fo["XpryDt"])
    print(f"✅ Using NSE data for {day}")

    print("Step 2/4: reading open interest...")
    stock_fut = futures_oi(fo, "STF")
    index_fut = futures_oi(fo, "IDF")
    symbols = list(stock_fut.index)
    expiry_warning = bool((fo.loc[fo["FinInstrmTp"].isin(["STF", "IDF"]), "XpryDt"] == pd.Timestamp(day)).any())

    print(f"Step 3/4: downloading daily prices for {len(symbols)} stocks...")
    tickers = [f"{s}.NS" for s in symbols] + [y for _, y in INDEXES]
    frames = get_prices(tickers)

    print("Step 4/4: scanning...")
    candles = {}
    for sym in symbols:
        d = candles_for(frames, f"{sym}.NS", day)
        if d is not None: candles[sym] = d
        
    scanned = len(candles)
    if scanned < len(symbols) * 0.5:
        return stop(f"⚠️ Yahoo only gave {scanned} of {len(symbols)} stocks. Skipped.", 1)

    spots = {s: float(d["c"].iloc[-1]) for s, d in candles.items()}
    index_candles = {name: candles_for(frames, yahoo, day) for name, yahoo in INDEXES}
    index_spots = {n: float(d["c"].iloc[-1]) for n, d in index_candles.items() if d is not None}
    stock_opt = option_levels(fo, "STO", day, spots)
    index_opt = option_levels(fo, "IDO", day, index_spots)
    pcr_bull_at, pcr_bear_at = pcr_cutoffs(stock_opt)
    ups = sum(1 for d in candles.values() if d["c"].iloc[-1] > d["c"].iloc[-2])
    downs = sum(1 for d in candles.values() if d["c"].iloc[-1] < d["c"].iloc[-2])

    bulls, bears, log_rows, context_rows = [], [], [], []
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
            "price_chg": round(price["chg"], 2),
            "oi_chg": None if pd.isna(oi_pct) else round(float(oi_pct), 2),
            "pcr": None if not lv else round(lv["pcr"], 3),
            "support": None if not lv else lv["support"],
            "resistance": None if not lv else lv["resistance"],
            "pdh": round(float(d["h"].iloc[-1]), 2), "pdl": round(float(d["l"].iloc[-1]), 2),
            "close": round(price["close"], 2),
        })
        
        side = decide(price, oi_bull, oi_bear, bull_real, bear_real, REQUIRE_REAL_OI_BUILDUP)
        strict_side = decide(price, oi_bull, oi_bear, bull_real, bear_real, True)
        loose_side = decide(price, oi_bull, oi_bear, bull_real, bear_real, False)
        log_side = strict_side or loose_side
        
        if log_side:
            log_rows.append({
                "date": f"{day:%Y-%m-%d}", "symbol": sym, "side": log_side,
                "strict": strict_side is not None, "close": round(price["close"], 2),
                "price_signals": "; ".join(price["bull"] if log_side == "bull" else price["bear"]),
                "oi_signals": "; ".join(oi_bull if log_side == "bull" else oi_bear),
            })
            
        if side is None: continue
        row = {
            "sym": sym, "close": price["close"], "chg": price["chg"],
            "price_labels": price["bull"] if side == "bull" else price["bear"],
            "oi_labels": oi_bull if side == "bull" else oi_bear,
            "levels_raw": lv, "oi_abs": 0 if pd.isna(oi_pct) else abs(oi_pct),
        }
        row["n"] = len(row["price_labels"]) + len(row["oi_labels"])
        (bulls if side == "bull" else bears).append(row)

    for rows in (bulls, bears): rows.sort(key=lambda r: (r["n"], r["oi_abs"]), reverse=True)

    index_blocks = []
    for name, _ in INDEXES:
        d = index_candles[name]
        if d is None:
            index_blocks.append(f"{name}: no price data")
            continue
        price = price_view(d)
        lv = index_opt.get(name)
        oi_pct = index_fut.loc[name, "oi_chg_pct"] if name in index_fut.index else np.nan
        oi_bull, oi_bear, bull_real, bear_real = oi_view(price["chg"], oi_pct, lv["pcr"] if lv else None, PCR_BULLISH_AT_OR_ABOVE, PCR_BEARISH_AT_OR_BELOW)
        side = decide(price, oi_bull, oi_bear, bull_real, bear_real, False)
        read = {"bull": "bullish, price and OI agree", "bear": "bearish, price and OI agree"}.get(side, "mixed, no agreement")
        head = f"{name} {price['close']:.1f} ({price['chg']:+.1f}%)"
        if lv: head += f" · PCR {lv['pcr']:.2f} (exp {lv['expiry']:%d-%b}) · {fmt_levels(lv)}"
        index_blocks += [head, f" Price: {', '.join(price['bull'] + price['bear']) or 'no signal'}", f" OI: {', '.join(oi_bull + oi_bear) or 'no signal'}", f" Read: {read}"]

    message = build_message(day, scanned, len(symbols), ups, downs, bulls, bears, index_blocks, expiry_warning)
    print(f"Data date {day} | scanned {scanned}/{len(symbols)} | bullish {len(bulls)} | bearish {len(bears)}")
    ok = send_telegram(message, token, chat_id)
    print("✅ Sent to Telegram." if ok else "⚠️ Could not send to Telegram.")

    try:
        log = add_todays_alerts(load_log(), day, log_rows)
        log = fill_outcomes(log, frames, day)
        log.to_csv(LOG_FILE, index=False)
        print(f"Alert log now has {len(log)} rows.")
        if allow_latest or today.weekday() == SCOREBOARD_WEEKDAY: send_telegram(build_scoreboard(log), token, chat_id)
    except Exception as e:
        print("⚠️ Tracker problem:", type(e).__name__, e)
        send_telegram(f"⚠️ Results tracker failed today ({type(e).__name__}). The report above is fine.", token, chat_id)
        
    try: save_context(context_rows, day)
    except Exception as e: print("⚠️ Could not save OI context:", type(e).__name__, e)
    
    return 0 if ok else 1

if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:
        print("❌ Scanner crashed:", type(e).__name__, e)
        code = 1
        try:
            tok, cid, probs = get_credentials()
            if not probs: send_telegram(f"⚠️ Scanner crashed: {type(e).__name__}: {str(e)[:200]}", tok, cid)
        except Exception: pass
    sys.exit(code)
