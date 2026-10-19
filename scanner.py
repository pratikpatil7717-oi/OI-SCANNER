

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

    today = dt.datetime.now(ZoneInfo("Asia/Kolkata")).date()
    allow_latest = os.environ.get("USE_LATEST", "0") == "1"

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

    bulls, bears = [], []
    for sym, d in candles.items():
        price = price_view(d)
        lv = stock_opt.get(sym)
        oi_pct = stock_fut.loc[sym, "oi_chg_pct"]
        oi_bull, oi_bear, bull_real, bear_real = oi_view(
            price["chg"], oi_pct, lv["pcr"] if lv else None, pcr_bull_at, pcr_bear_at)
        side = decide(price, oi_bull, oi_bear, bull_real, bear_real, REQUIRE_REAL_OI_BUILDUP)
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
    # The full report goes to Telegram only; the run log keeps just a short summary.
    print(f"Data date {day} | scanned {scanned}/{len(symbols)} | bullish {len(bulls)} | bearish {len(bears)}")
    ok = send_telegram(message, token, chat_id)
    print("✅ Sent to Telegram." if ok else "⚠️ Could not send to Telegram.")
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
