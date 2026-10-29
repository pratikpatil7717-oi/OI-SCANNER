# ===== EVENING SCANNER for GitHub Actions (NSE open interest + daily price signals) =====
# What it does: finds F&O stocks where a PRICE signal and an OI signal agree,
# adds a Nifty / BankNifty snapshot, and sends it all to your Telegram.
# It only reads public data and places NO orders.
# It runs by itself on GitHub every weekday evening (see scan.yml). Your Telegram token and chat ID
# come from GitHub Secrets, so nothing private is written in this file.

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

# ------------------------------------------------------------------ SETTINGS (safe to change)
PRICE_MOVE_MIN_PCT = 1.0         # OI build-up needs the price to move at least this % in the day
OI_MOVE_MIN_PCT = 3.0            # ...and total futures open interest to change at least this %
PCR_EXTREME_PCT = 10             # stocks: only the top / bottom 10% of PCR values count as a lean
PCR_BULLISH_AT_OR_ABOVE = 1.2    # indexes only: PCR at or above this = bullish lean
PCR_BEARISH_AT_OR_BELOW = 0.7    # indexes only: PCR at or below this = bearish lean
EMA_FAST, EMA_SLOW = 9, 21       # daily EMA trend
INCLUDE_COVERING_AND_UNWINDING = False   # True = also count short covering / long unwinding
REQUIRE_REAL_OI_BUILDUP = True   # True = a stock alert needs a real OI build-up (price AND futures OI moved); PCR alone is not enough
MAX_ALERTS_PER_SIDE = 10         # how many bullish and how many bearish ideas to send
MIN_CANDLES = 30                 # skip stocks with less price history than this
INDEXES = [("NIFTY", "^NSEI"), ("BANKNIFTY", "^NSEBANK")]   # (NSE name, Yahoo name)
LOG_FILE = "alerts_log.csv"      # the results tracker saves every alert here (inside your repo)
HORIZONS = (1, 3, 5)             # check each alert after this many trading days
SCOREBOARD_WEEKDAY = 4           # send the scoreboard on this weekday (Monday = 0, Friday = 4)
CONTEXT_FILE = "oi_context.csv"        # the evening scan saves its OI picture here for the live scan
LIVE_LOG_FILE = "live_alerts_log.csv"  # the live scan records its alerts here (this also stops repeats)
LIVE_EMA_FAST, LIVE_EMA_SLOW = 7, 17   # EMA pair on 5-minute candles (live scan)
LIVE_STALE_MIN = 12              # warn when the newest 5-minute candle is older than this many minutes
LIVE_SLOTS = [divmod(556 + 15 * i, 60) for i in range(24)] + [(15, 12)]   # India times scan.yml runs the live scan

# ------------------------------------------------------------------ IST timing (all times Indian)
IST               = ZoneInfo("Asia/Kolkata")
MARKET_OPEN_IST   = dt.time(9, 0)
MARKET_CLOSE_IST  = dt.time(15, 40)
EVENING_FROM_IST  = dt.time(16, 0)   # a real evening scan never runs before this
EARLY_MORNING_IST = dt.time(8, 0)    # a run before this IST is almost certainly mis-scheduled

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
    if t.lower().startswith("bot"):      # a real token starts with digits, so this is a copy slip
        t = t[3:]
    return t


def token_looks_ok(t):
    return bool(re.fullmatch(r"\d{6,12}:[A-Za-z0-9_-]{30,}", t))


def chat_id_looks_ok(c):
    return bool(re.fullmatch(r"-?\d{5,}", c))


def get_credentials():
    """Reads TELEGRAM_TOKEN and TELEGRAM_CHAT_ID from GitHub Secrets (environment variables)."""
    token = clean_token(os.environ.get("TELEGRAM_TOKEN", ""))
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    problems = []
    if not token_looks_ok(token):
        problems.append("TELEGRAM_TOKEN is missing or is not a full bot token (about 45 characters with a colon).")
    if not chat_id_looks_ok(chat_id):
        problems.append("TELEGRAM_CHAT_ID is missing or is not a number.")
    elif token and chat_id == token.split(":")[0]:
        problems.append("TELEGRAM_CHAT_ID is your BOT's own ID (the digits before the colon in the token). "
                        "Use your own chat ID instead.")
    return token, chat_id, problems


def check_telegram(token, chat_id):
    """Quick test before the long scan (sends nothing). Returns None if fine, else the problem."""
    base = f"https://api.telegram.org/bot{token}"
    try:
        r = requests.get(f"{base}/getMe", timeout=20)
    except Exception as e:
        return f"Could not reach Telegram ({type(e).__name__})."
    if r.status_code == 404:
        return "Telegram did not recognise that token (it is probably cut off or has extra characters)."
    if r.status_code == 401:
        return "Telegram says that token is not valid (was it revoked or regenerated in BotFather?)."
    if not r.ok:
        return f"Telegram answered HTTP {r.status_code} when checking the token."
    try:
        r2 = requests.get(f"{base}/getChat", params={"chat_id": chat_id}, timeout=20)
    except Exception as e:
        return f"Could not reach Telegram ({type(e).__name__})."
    if not r2.ok:
        return ("The token is fine, but Telegram cannot find that chat ID. Open your bot, press Start, "
                "send 'hi', then check the number.")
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
        r = requests.post(
            url,
            data={"chat_id": chat_id, "text": part, "disable_web_page_preview": True},
            timeout=30,
        )
        if not r.ok:
            print("❌ Telegram said:", r.status_code, r.text[:200])
            return False
    return True


# ------------------------------------------------------------------ NSE FILE
def make_session():
    s = requests.Session()
    s.headers.update(HEADERS)
    try:
        s.get("https://www.nseindia.com", timeout=20)  # picks up the cookies NSE expects
    except Exception as e:
        print("Note: NSE home page did not respond:", type(e).__name__)
    return s


def fo_url(day):
    return ("https://nsearchives.nseindia.com/content/fo/"
            f"BhavCopy_NSE_FO_0_0_0_{day:%Y%m%d}_F_0000.csv.zip")


def fetch_fo(session, day):
    """One try for one date. Returns (DataFrame or None, short note)."""
    try:
        r = session.get(fo_url(day), timeout=60)
    except Exception as e:
        return None, f"connection problem ({type(e).__name__})"
    if r.status_code == 200 and r.content[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(r.content))
        df = pd.read_csv(z.open(z.namelist()[0]))
        df.columns = df.columns.str.strip()
        return df, "ok"
    return None, f"HTTP {r.status_code}"


def get_fo(session, today, allow_latest):
    """Scheduled runs want TODAY's file and wait a little if NSE is late.
    Manual test runs (allow_latest) may fall back to the most recent file."""
    tries = 1 if allow_latest else int(os.environ.get("WAIT_TRIES", "4"))
    pause = int(os.environ.get("WAIT_SECONDS", "600"))
    note = "not tried"
    for i in range(tries):
        df, note = fetch_fo(session, today)
        if df is not None:
            return today, df, note
        print(f"  {today}: no file yet ({note})")
        if i < tries - 1:
            print(f"  waiting {pause // 60} minutes, then trying again...")
            time.sleep(pause)
    if allow_latest:
        for back in range(1, 9):
            day = today - dt.timedelta(days=back)
            if day.weekday() >= 5:
                continue
            df, fallback_note = fetch_fo(session, day)
            if df is not None:
                return day, df, fallback_note
            print(f"  {day}: no file ({fallback_note})")
    return None, None, note


def futures_oi(fo, kind):
    """Total futures OI and its % change per symbol (all expiries added together)."""
    g = fo[fo["FinInstrmTp"] == kind].groupby("TckrSymb")[["OpnIntrst", "ChngInOpnIntrst"]].sum()
    before = g["OpnIntrst"] - g["ChngInOpnIntrst"]
    g["oi_chg_pct"] = np.where(before > 0, g["ChngInOpnIntrst"] / before * 100, np.nan)
    return g


def option_levels(fo, kind, day, spots):
    """PCR and OI levels for the nearest expiry that is still after the data date.
    Support = biggest put-OI strike at or below the price; resistance = biggest call-OI strike
    at or above it."""
    out = {}
    day_ts = pd.Timestamp(day)
    opt = fo[fo["FinInstrmTp"] == kind]
    for sym, g in opt.groupby("TckrSymb"):
        g = g[g["XpryDt"] > day_ts]
        if g.empty:
            continue
        g = g[g["XpryDt"] == g["XpryDt"].min()]
        ce, pe = g[g["OptnTp"] == "CE"], g[g["OptnTp"] == "PE"]
        ce_oi, pe_oi = ce["OpnIntrst"].sum(), pe["OpnIntrst"].sum()
        if ce.empty or pe.empty or ce_oi <= 0:
            continue
        spot = spots.get(sym)
        sup_pool, res_pool = pe, ce
        if spot is not None:
            if not pe[pe["StrkPric"] <= spot].empty:
                sup_pool = pe[pe["StrkPric"] <= spot]
            if not ce[ce["StrkPric"] >= spot].empty:
                res_pool = ce[ce["StrkPric"] >= spot]
        out[sym] = {
            "expiry": g["XpryDt"].iloc[0].date(),
            "pcr": float(pe_oi / ce_oi),
            "resistance": float(res_pool.loc[res_pool["OpnIntrst"].idxmax(), "StrkPric"]),
            "support": float(sup_pool.loc[sup_pool["OpnIntrst"].idxmax(), "StrkPric"]),
        }
    return out


def pcr_cutoffs(levels):
    """For stocks: PCR values in the top / bottom slice of today's universe count as a lean."""
    vals = np.array([v["pcr"] for v in levels.values()])
    if len(vals) < 30:
        return PCR_BULLISH_AT_OR_ABOVE, PCR_BEARISH_AT_OR_BELOW
    top = float(np.percentile(vals, 100 - PCR_EXTREME_PCT))
    bottom = float(np.percentile(vals, PCR_EXTREME_PCT))
    return max(top, 1.0), min(bottom, 1.0)   # bullish only above 1.0, bearish only below 1.0


# ------------------------------------------------------------------ YAHOO PRICES
def _to_naive_dates(df):
    out = df.copy()
    idx = pd.to_datetime(out.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    out.index = idx.normalize()
    return out


def _download(tickers):
    try:
        import yfinance as yf
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "yfinance"], check=False)
        import yfinance as yf
    px = yf.download(
        tickers, period="8mo", interval="1d",
        auto_adjust=False, progress=False, threads=True,
    )
    if not isinstance(px.columns, pd.MultiIndex):   # happens when only one ticker comes back
        px.columns = pd.MultiIndex.from_product([px.columns, tickers[:1]])
    return {k: _to_naive_dates(px[k]) for k in ["Close", "High", "Low"]}


def get_prices(tickers):
    frames = _download(tickers)

    def good(fr):
        return [t for t in tickers if t in fr["Close"].columns
                and fr["Close"][t].notna().sum() >= MIN_CANDLES]

    missing = [t for t in tickers if t not in good(frames)]
    if missing and len(missing) < len(tickers):      # one retry for the gaps
        print(f"  retrying {len(missing)} tickers Yahoo skipped...")
        try:
            retry = _download(missing)
            frames = {k: frames[k].combine_first(retry[k]) for k in frames}
        except Exception as e:
            print("  retry failed:", e)
    return frames


def candles_for(frames, ticker, day):
    """Daily close/high/low for one ticker, up to the NSE data date (drops any newer partial day)."""
    if ticker not in frames["Close"].columns:
        return None
    d = pd.DataFrame({
        "c": frames["Close"][ticker],
        "h": frames["High"][ticker],
        "l": frames["Low"][ticker],
    }).dropna()
    d = d.loc[:pd.Timestamp(day)]
    if len(d) < MIN_CANDLES or d.index[-1] != pd.Timestamp(day):
        return None
    return d


# ------------------------------------------------------------------ SIGNALS
def price_view(d):
    last, prev = d.iloc[-1], d.iloc[-2]
    ema_f = d["c"].ewm(span=EMA_FAST, adjust=False).mean().iloc[-1]
    ema_s = d["c"].ewm(span=EMA_SLOW, adjust=False).mean().iloc[-1]
    bull, bear = [], []
    if last["c"] > prev["h"]:
        bull.append("PDH breakout")
    if last["c"] < prev["l"]:
        bear.append("PDL breakdown")
    if last["h"] > prev["h"] and last["c"] < prev["h"]:
        bear.append("PDH rejection")
    if last["l"] < prev["l"] and last["c"] > prev["l"]:
        bull.append("PDL rejection")
    if ema_f > ema_s and last["c"] > ema_f:
        bull.append(f"EMA{EMA_FAST}/{EMA_SLOW} trend up")
    if ema_f < ema_s and last["c"] < ema_f:
        bear.append(f"EMA{EMA_FAST}/{EMA_SLOW} trend down")
    return {
        "close": float(last["c"]),
        "chg": float((last["c"] / prev["c"] - 1) * 100),
        "bull": bull,
        "bear": bear,
    }


def oi_view(price_chg, oi_chg, pcr, pcr_bull_at, pcr_bear_at):
    """Returns (bullish labels, bearish labels, bull_real, bear_real).
    'real' = a genuine futures OI build-up (price and OI both moved enough), not just a PCR lean."""
    bull, bear = [], []
    bull_real = bear_real = False
    if oi_chg is not None and not pd.isna(oi_chg):
        up = price_chg >= PRICE_MOVE_MIN_PCT
        down = price_chg <= -PRICE_MOVE_MIN_PCT
        oi_up = oi_chg >= OI_MOVE_MIN_PCT
        oi_down = oi_chg <= -OI_MOVE_MIN_PCT
        if up and oi_up:
            bull.append(f"Long build-up (OI {oi_chg:+.1f}%)")
            bull_real = True
        if down and oi_up:
            bear.append(f"Short build-up (OI {oi_chg:+.1f}%)")
            bear_real = True
        if INCLUDE_COVERING_AND_UNWINDING:
            if up and oi_down:
                bull.append(f"Short covering (OI {oi_chg:+.1f}%)")
                bull_real = True
            if down and oi_down:
                bear.append(f"Long unwinding (OI {oi_chg:+.1f}%)")
                bear_real = True
    if pcr is not None:
        if pcr >= pcr_bull_at:
            bull.append(f"PCR {pcr:.2f} (bullish lean)")
        if pcr <= pcr_bear_at:
            bear.append(f"PCR {pcr:.2f} (bearish lean)")
    return bull, bear, bull_real, bear_real


def decide(price, oi_bull, oi_bear, bull_real, bear_real, strict):
    """Alert only when a price signal and an OI signal point the same way.
    In strict mode the OI signal must include a real build-up, not just a PCR lean."""
    bull_ok = bool(price["bull"] and oi_bull and (bull_real or not strict))
    bear_ok = bool(price["bear"] and oi_bear and (bear_real or not strict))
    if bull_ok and not bear_ok:
        return "bull"
    if bear_ok and not bull_ok:
        return "bear"
    return None


# ------------------------------------------------------------------ MESSAGE
def fmt_levels(lv):
    return f"S {lv['support']:.0f} / R {lv['resistance']:.0f}"


def build_message(day, scanned, total, ups, downs, bulls, bears, index_blocks, expiry_warning):
    lines = [
        "📊 Daily OI + price scan",
        f"NSE data as of {day:%d-%b-%Y} · scanned {scanned} of {total} F&O stocks",
        f"Breadth: {ups} up / {downs} down",
        ("Rule: a price signal AND a real OI build-up must agree."
         if REQUIRE_REAL_OI_BUILDUP else "Rule: a price signal AND an OI signal must agree."),
    ]
    if expiry_warning:
        lines.append("⚠️ Some contracts expired on this date, so OI changes can look distorted.")
    lines += ["", "🧭 INDEX SNAPSHOT"] + index_blocks

    for title, rows in (("🟢 BULLISH", bulls), ("🔴 BEARISH", bears)):
        shown = rows[:MAX_ALERTS_PER_SIDE]
        head = f"{title} ({len(rows)})"
        if len(rows) > len(shown):
            head = f"{title} ({len(rows)}, showing the top {len(shown)})"
        lines += ["", head]
        if not rows:
            lines.append("None today.")
        for i, r in enumerate(shown, 1):
            lines.append(f"{i}. {r['sym']} {r['close']:.2f} ({r['chg']:+.1f}%)")
            lines.append(f" Price: {', '.join(r['price_labels'])}")
            lines.append(f" OI: {', '.join(r['oi_labels'])}")
            if r["levels_raw"]:
                lines.append(f" {fmt_levels(r['levels_raw'])}")
    lines += [
        "",
        "S = biggest put-OI strike at/below the price, R = biggest call-OI strike at/above it "
        "(nearest expiry).",
        f"Stock PCR lean = top/bottom {PCR_EXTREME_PCT}% of F&O stocks today (bullish only above 1.0, "
        f"bearish only below 1.0); index PCR lean = {PCR_BULLISH_AT_OR_ABOVE} or more / "
        f"{PCR_BEARISH_AT_OR_BELOW} or less.",
        "A screening aid, not trade advice.",
    ]
    if REQUIRE_REAL_OI_BUILDUP:
        lines.insert(-1, "Strict mode: stock alerts need a real OI build-up (price and futures OI both moved); "
                         "PCR only adds support. The index snapshot still uses PCR.")
    return "\n".join(lines)


# ------------------------------------------------------------------ RESULTS TRACKER (paper mode)
LOG_COLUMNS = (["date", "symbol", "side", "strict", "close", "price_signals", "oi_signals"]
               + [f"ret_{k}d" for k in HORIZONS] + [f"nifty_{k}d" for k in HORIZONS])


def load_log():
    if not os.path.exists(LOG_FILE):
        return pd.DataFrame(columns=LOG_COLUMNS)
    df = pd.read_csv(LOG_FILE, dtype={"date": str, "symbol": str, "side": str,
                                      "price_signals": str, "oi_signals": str})
    for c in LOG_COLUMNS:
        if c not in df.columns:
            df[c] = np.nan
    df["strict"] = df["strict"].astype(str).str.strip().str.lower().isin(["true", "1"])
    return df[LOG_COLUMNS]


def add_todays_alerts(log, day, rows):
    """Replace anything already logged for this date, so re-runs never duplicate."""
    day_s = f"{day:%Y-%m-%d}"
    log = log[log["date"] != day_s]
    if not rows:
        return log.reset_index(drop=True)
    new = pd.DataFrame(rows).reindex(columns=LOG_COLUMNS)
    if log.empty:
        return new.reset_index(drop=True)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        return pd.concat([log, new], ignore_index=True)


def closes_upto(frames, ticker, cut):
    """Daily closes for one ticker, never beyond the NSE data date."""
    if ticker not in frames["Close"].columns:
        return pd.Series(dtype=float)
    return frames["Close"][ticker].dropna().loc[:cut]


def forward_return(series, d0, k):
    """% change from the close on d0 to the close k trading days later (NaN if not there yet)."""
    if len(series) == 0 or d0 not in series.index:
        return np.nan
    pos = series.index.get_loc(d0)
    if pos + k >= len(series):
        return np.nan
    return float((series.iloc[pos + k] / series.iloc[pos] - 1) * 100)


def fill_outcomes(log, frames, day):
    """Fill in the 1/3/5-day results once those trading days have happened."""
    cut = pd.Timestamp(day)
    nifty = closes_upto(frames, INDEXES[0][1], cut)
    cache = {}
    log = log.copy()
    for i in log.index:
        d0 = pd.Timestamp(log.at[i, "date"])
        sym = log.at[i, "symbol"]
        for k in HORIZONS:
            if pd.notna(log.at[i, f"ret_{k}d"]):
                continue
            if sym not in cache:
                cache[sym] = closes_upto(frames, f"{sym}.NS", cut)
            r = forward_return(cache[sym], d0, k)
            if pd.isna(r):
                continue
            log.at[i, f"ret_{k}d"] = r
            log.at[i, f"nifty_{k}d"] = forward_return(nifty, d0, k)
    return log


def stats_for(df, side, k):
    sub = df[df["side"] == side]
    ret = pd.to_numeric(sub[f"ret_{k}d"], errors="coerce")
    bench = pd.to_numeric(sub[f"nifty_{k}d"], errors="coerce")
    have = ret.notna()
    if not have.any():
        return None
    sign = 1 if side == "bull" else -1
    moved = sign * ret[have]                     # positive = moved the way the alert said
    excess = sign * (ret[have] - bench[have])    # the same, minus Nifty's move
    return {
        "n": int(have.sum()),
        "hit": float((moved > 0).mean() * 100),
        "avg": float(moved.mean()),
        "excess": float(excess.mean()) if excess.notna().any() else None,
    }


def build_scoreboard(log):
    strict_on = REQUIRE_REAL_OI_BUILDUP
    sent = log[log["strict"]] if strict_on else log
    extras = log[~log["strict"]] if strict_on else log.iloc[0:0]
    first = log["date"].min() if len(log) else "-"
    lines = [
        "📈 Results scoreboard (paper only: no orders were placed)",
        f"{len(log)} alerts logged since {first}. Each alert is measured from its alert-day close, before costs.",
    ]
    sizes, any_result = [], False

    lines += ["", "AS SENT TO YOU" + (" (strict rule)" if strict_on else "")]
    for side, label in (("bull", "🟢 Bullish"), ("bear", "🔴 Bearish")):
        lines.append(label)
        for k in HORIZONS:
            s = stats_for(sent, side, k)
            if s is None:
                lines.append(f" {k}d: no results yet")
                continue
            any_result = True
            sizes.append(s["n"])
            vs = "" if s["excess"] is None else f" · vs Nifty {s['excess']:+.1f}%"
            lines.append(f" {k}d: {s['n']} alerts · hit {s['hit']:.0f}% · avg {s['avg']:+.1f}%{vs}")

    if strict_on:
        lines += ["", "PCR-ONLY EXTRAS (not sent to you)"]
        for side, label in (("bull", "🟢 Bullish"), ("bear", "🔴 Bearish")):
            parts = []
            for k in HORIZONS:
                s = stats_for(extras, side, k)
                parts.append(f"{k}d no results yet" if s is None else f"{k}d hit {s['hit']:.0f}% ({s['n']})")
                if s is not None:
                    any_result = True
            lines.append(f"{label}: " + " · ".join(parts))

    if not any_result:
        lines += ["", "No results yet: alerts need 1 to 5 trading days to play out, so numbers will appear in a few days."]
    lines += [
        "",
        "hit = share of alerts that moved the way they said. vs Nifty = that move minus Nifty's move over the same days.",
    ]
    if sizes and min(sizes) < 30:
        lines.append("⚠️ Fewer than about 30 alerts per row is mostly luck. Judge after a few months, not a few days.")
    return "\n".join(lines)


# ------------------------------------------------------------------ LIVE SCAN (market hours)
LIVE_LOG_COLUMNS = ["date", "time", "symbol", "side", "price", "price_signals", "oi_context"]


def pick_mode(now_ist):
    """MODE=live or MODE=evening forces a mode. auto = by the IST clock."""
    m = os.environ.get("MODE", "auto").strip().lower()
    if m in ("live", "evening"):
        return m
    if now_ist.weekday() >= 5:                              # weekend: no live market
        return "evening"
    if MARKET_OPEN_IST <= now_ist.time() <= MARKET_CLOSE_IST:
        return "live"
    return "evening"


def scan_target_date(now_ist, mode):
    """Which trading day's NSE file this run wants.
    An evening scan fired before ~8 AM IST (mis-timed cron / late GitHub queue) wants the
    last *completed* trading day, not the fresh calendar day (which has no NSE file yet)."""
    d = now_ist.date()
    if mode == "evening" and now_ist.time() < EARLY_MORNING_IST:
        d -= dt.timedelta(days=1)
    while d.weekday() >= 5:                                 # roll back over the weekend
        d -= dt.timedelta(days=1)
    return d


def minutes_late(now_ist):
    """Minutes since the closest scheduled live slot (None if no slot in the last 90 minutes)."""
    best = None
    for h, m in LIVE_SLOTS:
        slot = now_ist.replace(hour=h, minute=m, second=0, microsecond=0)
        gap = (now_ist - slot).total_seconds() / 60
        if 0 <= gap <= 90 and (best is None or gap < best):
            best = gap
    return best


def save_context(rows, day):
    """The evening scan saves each stock's OI picture so the live scan can use it the next morning."""
    if not rows:
        return
    df = pd.DataFrame(rows)
    df.insert(0, "data_date", f"{day:%Y-%m-%d}")
    df.to_csv(CONTEXT_FILE, index=False)


def load_context():
    if not os.path.exists(CONTEXT_FILE):
        return None
    df = pd.read_csv(CONTEXT_FILE, dtype={"symbol": str, "real_side": str, "oi_label": str,
                                          "pcr_label": str, "data_date": str})
    for c in ("real_side", "oi_label", "pcr_label"):
        df[c] = df[c].fillna("")
    return df


def get_intraday(tickers):
    """Yahoo 5-minute candles (last 5 sessions) for the watchlist, with times in India time."""
    try:
        import yfinance as yf
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "yfinance"], check=False)
        import yfinance as yf
    px = yf.download(tickers, period="5d", interval="5m",
                     auto_adjust=False, progress=False, threads=True)
    if not isinstance(px.columns, pd.MultiIndex):
        px.columns = pd.MultiIndex.from_product([px.columns, tickers[:1]])
    out = {}
    for t in tickers:
        if t not in px["Close"].columns:
            continue
        d = pd.DataFrame({"c": px["Close"][t], "h": px["High"][t],
                          "l": px["Low"][t], "v": px["Volume"][t]}).dropna(subset=["c", "h", "l"])
        if d.empty:
            continue
        idx = pd.to_datetime(d.index)
        d.index = idx.tz_localize("Asia/Kolkata") if idx.tz is None else idx.tz_convert("Asia/Kolkata")
        out[t] = d
    return out


def live_view(d, session_day, pdh, pdl):
    """Signals from 5-minute candles: price vs yesterday's high/low and VWAP, plus the EMA trend."""
    today = d[d.index.date == session_day]
    if today.empty:
        return None
    closes = d["c"][d.index <= today.index[-1]]
    ema_f = closes.ewm(span=LIVE_EMA_FAST, adjust=False).mean().iloc[-1]
    ema_s = closes.ewm(span=LIVE_EMA_SLOW, adjust=False).mean().iloc[-1]
    vol = today["v"].fillna(0)
    vwap = (float(((today["h"] + today["l"] + today["c"]) / 3 * vol).sum() / vol.sum())
            if vol.sum() > 0 else float("nan"))
    last, hi, lo = float(today["c"].iloc[-1]), float(today["h"].max()), float(today["l"].min())
    enough = len(today) >= 3          # VWAP / EMA mean little before about 15 minutes of trading
    bull, bear = [], []
    if pd.notna(pdh):
        if last > pdh:
            bull.append("PDH breakout")
        if hi > pdh and last < pdh:
            bear.append("PDH rejection")
    if pd.notna(pdl):
        if last < pdl:
            bear.append("PDL breakdown")
        if lo < pdl and last > pdl:
            bull.append("PDL rejection")
    if enough and pd.notna(vwap):
        tag = f"VWAP + EMA{LIVE_EMA_FAST}/{LIVE_EMA_SLOW}"
        if last > vwap and ema_f > ema_s and last > ema_f:
            bull.append(f"{tag} up")
        if last < vwap and ema_f < ema_s and last < ema_f:
            bear.append(f"{tag} down")
    return {"last": last, "bull": bull, "bear": bear, "end": today.index[-1] + pd.Timedelta(minutes=5)}


def load_live_log():
    if not os.path.exists(LIVE_LOG_FILE):
        return pd.DataFrame(columns=LIVE_LOG_COLUMNS)
    df = pd.read_csv(LIVE_LOG_FILE, dtype=str).fillna("")
    for c in LIVE_LOG_COLUMNS:
        if c not in df.columns:
            df[c] = ""
    return df[LIVE_LOG_COLUMNS]


def run_live(token, chat_id, now_ist, allow_latest):
    """Market-hours scan: last session's real OI build-ups are the watchlist; live 5-minute price decides."""
    first_run = now_ist.time() < dt.time(9, 30)
    last_run = now_ist.time() >= dt.time(15, 5)
    verbose = first_run or last_run or allow_latest      # these runs always message you
    late = None if allow_latest else minutes_late(now_ist)
    stamp = f"{now_ist:%H:%M} IST"

    def note(msg, code=0):
        print(msg)
        if verbose:
            send_telegram(msg, token, chat_id)
        return code

    ctx = load_context()
    if ctx is None or ctx.empty:
        return note("ℹ️ Live scan: no OI picture saved yet. Run the workflow once with mode = evening "
                    "(it saves oi_context.csv), then the live scans will work.")
    watch = ctx[ctx["real_side"].isin(["bull", "bear"])]
    if watch.empty:
        return note(f"ℹ️ Live scan {stamp}: no stock had a real OI build-up last session, so there is nothing to watch.")
    n_bull, n_bear = int((watch["real_side"] == "bull").sum()), int((watch["real_side"] == "bear").sum())

    try:
        data = get_intraday([f"{s}.NS" for s in watch["symbol"]])
    except Exception as e:
        return note(f"⚠️ Live scan {stamp}: could not get Yahoo candles ({type(e).__name__}).", 1)
    complete, opening_only = {}, False
    for t, d in data.items():
        finished = d[d.index + pd.Timedelta(minutes=5) <= now_ist]      # drop the candle still forming
        if not (finished.index.date == now_ist.date()).any() and (d.index.date == now_ist.date()).any():
            finished = d          # first candle of the day is still forming: use it for the price check only
            opening_only = True
        if not finished.empty:
            complete[t] = finished
    if not complete:
        return note(f"⚠️ Live scan {stamp}: Yahoo returned no usable candles.", 1)

    session_day, test_note = now_ist.date(), ""
    if not any((d.index.date == session_day).any() for d in complete.values()):
        if allow_latest:
            session_day = max(d.index.date.max() for d in complete.values())
            test_note = f"🧪 Test run: the market is closed now, so this used the last session ({session_day:%d-%b})."
        else:
            return note(f"ℹ️ Live scan {stamp}: no candles for today yet (market holiday, or Yahoo is late). Skipped.")

    log = load_live_log()
    day_s = f"{session_day:%Y-%m-%d}"
    done = {(r.symbol, r.side) for r in log[log["date"] == day_s].itertuples()}
    new_rows, lines, newest_end = [], [], None
    for r in watch.itertuples():
        d = complete.get(f"{r.symbol}.NS")
        if d is None:
            continue
        v = live_view(d, session_day, r.pdh, r.pdl)
        if v is None:
            continue
        if newest_end is None or v["end"] > newest_end:
            newest_end = v["end"]
        sig = v["bull"] if r.real_side == "bull" else v["bear"]
        if not sig or (r.symbol, r.real_side) in done:
            continue
        move = (v["last"] / r.close - 1) * 100 if pd.notna(r.close) and r.close else float("nan")
        oi_text = r.oi_label + (f", {r.pcr_label}" if r.pcr_label else "")
        lines.append(f"{'🟢' if r.real_side == 'bull' else '🔴'} {r.symbol} {v['last']:.2f} ({move:+.1f}% vs last close)")
        lines.append(f" Price now: {', '.join(sig)}")
        lines.append(f" OI (last session): {oi_text}")
        if pd.notna(r.support) and pd.notna(r.resistance):
            lines.append(f" S {r.support:.0f} / R {r.resistance:.0f}")
        new_rows.append({"date": day_s, "time": f"{now_ist:%H:%M}", "symbol": r.symbol, "side": r.real_side,
                         "price": f"{v['last']:.2f}", "price_signals": "; ".join(sig), "oi_context": r.oi_label})

    age = None
    if newest_end is not None and session_day == now_ist.date():
        age = max(0.0, (now_ist - newest_end).total_seconds() / 60)
    warnings_ = []
    if age is not None and age > LIVE_STALE_MIN:
        warnings_.append(f"⚠️ The newest candle ended {age:.0f} min ago, so Yahoo's NSE data looks delayed. "
                         "These prices are behind the market.")
    if opening_only:
        warnings_.append("ℹ️ Opening scan: only the first 5-minute candle exists, so this checked price against "
                         "yesterday's high/low only. VWAP and EMA signals start at the 09:31 scan.")
    if late is not None and late > 4:
        warnings_.append(f"⏱ This run started {late:.0f} min after its scheduled time (GitHub was late).")

    if new_rows and not test_note:
        pd.concat([log, pd.DataFrame(new_rows)], ignore_index=True).to_csv(LIVE_LOG_FILE, index=False)
    print(f"Live scan {stamp} | watchlist {len(watch)} | candles for {len(complete)} | new alerts {len(new_rows)}"
          + (f" | data age {age:.0f} min" if age is not None else ""))

    parts = []
    if test_note:
        parts.append(test_note)
    if lines:
        parts.append(f"⚡ Live alerts · {stamp}\n" + "\n".join(lines))
    elif verbose:
        parts.append(f"⚡ Live scan · {stamp}: no new alerts.")
    if verbose:
        age_txt = "" if age is None else f" Newest candle ended {age:.0f} min ago."
        parts.append(f"Watchlist: {len(watch)} stocks with a real OI build-up last session "
                     f"({n_bull} bullish, {n_bear} bearish). Candles: Yahoo 5-minute, "
                     f"EMA{LIVE_EMA_FAST}/{LIVE_EMA_SLOW} + VWAP + yesterday's high/low.{age_txt}")
    if last_run and not test_note:
        today_log = pd.concat([log, pd.DataFrame(new_rows)], ignore_index=True) if new_rows else log
        todays = today_log[today_log["date"] == day_s]
        if len(todays):
            parts.append("Today's live alerts: " + ", ".join(
                f"{'🟢' if s == 'bull' else '🔴'}{sym} {t} @ {p}"
                for sym, s, t, p in zip(todays["symbol"], todays["side"], todays["time"], todays["price"])))
        else:
            parts.append("No live alerts fired today.")
    if parts:
        parts += warnings_
        parts.append("OI is last session's; only the price is live. A screening aid, not trade advice.")
        send_telegram("\n\n".join(parts), token, chat_id)
    return 0


# ------------------------------------------------------------------ MAIN
def main():
    token, chat_id, problems = get_credentials()
    if problems:
        for p in problems:
            print("❌", p)
        print("Fix the secrets in GitHub (Settings > Secrets and variables > Actions) and run again.")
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
    print(f"IST clock: {now_ist:%Y-%m-%d %H:%M} "
          f"(UTC {now_ist.astimezone(dt.timezone.utc):%H:%M}) | mode: {mode}")

    if mode == "live":
        return run_live(token, chat_id, now_ist, allow_latest)

    if now_ist.time() < EVENING_FROM_IST:
        print(f"⚠️ Evening scan started at {now_ist:%H:%M} IST — before the market closes. "
              "If you expected a night alert, scan.yml is probably scheduled in UTC, not IST.")

    today = scan_target_date(now_ist, mode)

    print("Step 1/4: getting NSE's F&O file...")
    session = make_session()
    day, fo, note = get_fo(session, today, allow_latest)
    if fo is None:
        if note.startswith(("HTTP 403", "HTTP 401", "HTTP 429", "connection")):
            return stop(f"⚠️ Could not get NSE's file from GitHub's servers ({note}). "
                        "NSE may be blocking them. Tell Claude.", 1)
        return stop(f"ℹ️ No NSE F&O file for {today:%d-%b-%Y} ({note}). "
                    "Probably a market holiday, so today's scan was skipped.", 0)
    needed = ["FinInstrmTp", "TckrSymb", "XpryDt", "StrkPric", "OptnTp", "OpnIntrst", "ChngInOpnIntrst"]
    missing = [c for c in needed if c not in fo.columns]
    if missing:
        return stop(f"⚠️ NSE changed its file layout (missing {missing}). Tell Claude.", 1)
    fo["XpryDt"] = pd.to_datetime(fo["XpryDt"])
    print(f"✅ Using NSE data for {day}")

    print("Step 2/4: reading open interest...")
    stock_fut = futures_oi(fo, "STF")
    index_fut = futures_oi(fo, "IDF")
    symbols = list(stock_fut.index)
    expiry_warning = bool(
        (fo.loc[fo["FinInstrmTp"].isin(["STF", "IDF"]), "XpryDt"] == pd.Timestamp(day)).any())

    print(f"Step 3/4: downloading daily prices for {len(symbols)} stocks...")
    tickers = [f"{s}.NS" for s in symbols] + [y for _, y in INDEXES]
    frames = get_prices(tickers)

    print("Step 4/4: scanning...")
    candles = {}
    for sym in symbols:
        d = candles_for(frames, f"{sym}.NS", day)
        if d is not None:
            candles[sym] = d
    scanned = len(candles)
    if scanned < len(symbols) * 0.5:
        return stop(f"⚠️ Yahoo only gave usable prices for {scanned} of {len(symbols)} stocks, "
                    "so today's scan was skipped.", 1)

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
        oi_bull, oi_bear, bull_real, bear_real = oi_view(
            price["chg"], oi_pct, lv["pcr"] if lv else None, pcr_bull_at, pcr_bear_at)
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
        log_side = strict_side or loose_side       # the tracker keeps both kinds, flagged
        if log_side:
            log_rows.append({
                "date": f"{day:%Y-%m-%d}", "symbol": sym, "side": log_side,
                "strict": strict_side is not None, "close": round(price["close"], 2),
                "price_signals": "; ".join(price["bull"] if log_side == "bull" else price["bear"]),
                "oi_signals": "; ".join(oi_bull if log_side == "bull" else oi_bear),
            })
        if side is None:
            continue
        row = {
            "sym": sym, "close": price["close"], "chg": price["chg"],
            "price_labels": price["bull"] if side == "bull" else price["bear"],
            "oi_labels": oi_bull if side == "bull" else oi_bear,
            "levels_raw": lv,
            "oi_abs": 0 if pd.isna(oi_pct) else abs(oi_pct),
        }
        row["n"] = len(row["price_labels"]) + len(row["oi_labels"])
        (bulls if side == "bull" else bears).append(row)

    for rows in (bulls, bears):
        rows.sort(key=lambda r: (r["n"], r["oi_abs"]), reverse=True)

    index_blocks = []
    for name, _ in INDEXES:
        d = index_candles[name]
        if d is None:
            index_blocks.append(f"{name}: no price data")
            continue
        price = price_view(d)
        lv = index_opt.get(name)
        oi_pct = index_fut.loc[name, "oi_chg_pct"] if name in index_fut.index else np.nan
        oi_bull, oi_bear, bull_real, bear_real = oi_view(
            price["chg"], oi_pct, lv["pcr"] if lv else None,
            PCR_BULLISH_AT_OR_ABOVE, PCR_BEARISH_AT_OR_BELOW)
        side = decide(price, oi_bull, oi_bear, bull_real, bear_real, False)
        read = {"bull": "bullish, price and OI agree", "bear": "bearish, price and OI agree"}.get(
            side, "mixed, no agreement")
        head = f"{name} {price['close']:.1f} ({price['chg']:+.1f}%)"
        if lv:
            head += f" · PCR {lv['pcr']:.2f} (exp {lv['expiry']:%d-%b}) · {fmt_levels(lv)}"
        index_blocks += [
            head,
            f" Price: {', '.join(price['bull'] + price['bear']) or 'no signal'}",
            f" OI: {', '.join(oi_bull + oi_bear) or 'no signal'}",
            f" Read: {read}",
        ]

    message = build_message(day, scanned, len(symbols), ups, downs, bulls, bears,
                            index_blocks, expiry_warning)
    print(f"Data date {day} | scanned {scanned}/{len(symbols)} | bullish {len(bulls)} | bearish {len(bears)}")
    ok = send_telegram(message, token, chat_id)
    print("✅ Sent to Telegram." if ok else "⚠️ Could not send to Telegram.")

    try:
        log = add_todays_alerts(load_log(), day, log_rows)
        log = fill_outcomes(log, frames, day)
        log.to_csv(LOG_FILE, index=False)
        print(f"Alert log now has {len(log)} rows.")
        if allow_latest or today.weekday() == SCOREBOARD_WEEKDAY:
            send_telegram(build_scoreboard(log), token, chat_id)
    except Exception as e:
        print("⚠️ Tracker problem:", type(e).__name__, e)
        send_telegram(f"⚠️ The results tracker failed today ({type(e).__name__}: {str(e)[:150]}). "
                      "The daily report above is fine.", token, chat_id)
    try:
        save_context(context_rows, day)
    except Exception as e:
        print("⚠️ Could not save the OI picture for the live scan:", type(e).__name__, e)
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:
        print("❌ Scanner crashed:", type(e).__name__, e)
        code = 1
        try:
            tok, cid, probs = get_credentials()
            if not probs:
                send_telegram(f"⚠️ Scanner crashed: {type(e).__name__}: {str(e)[:200]}", tok, cid)
        except Exception:
            pass
    sys.exit(code)
