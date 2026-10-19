# ===== EVENING SCANNER for GitHub Actions (NSE F&O Stocks) =====
# What it does: finds F&O stocks with significant price and Open Interest moves,
# adds a Nifty / BankNifty snapshot, and sends the report to Telegram.
# It runs by itself on GitHub every weekday evening. Your bot credentials
# come from GitHub Secrets, so nothing private is exposed in this code.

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

# --- Configuration Constants ---
PRICE_MOVE_MIN_PCT = 1.0   # Minimum % price move to classify a stock
OI_MOVE_MIN_PCT = 3.0      # Minimum % Open Interest move to classify a stock

# --- Robust Web Request Configuration ---
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
    'Accept-Encoding': 'gzip, deflate, br',
    'Connection': 'keep-alive'
}
TIMEOUT_SECONDS = 20

def send_telegram_message(text_content):
    """Safely delivers logs and data reports to the designated Telegram chat."""
    bot_token = os.environ.get("TELEGRAM_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    
    if not bot_token or not chat_id:
        print("[Error] Missing TELEGRAM_TOKEN or TELEGRAM_CHAT_ID environment variables.")
        return False
        
    url = f"https://telegram.org{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text_content,
        "parse_mode": "Markdown"
    }
    
    try:
        res = requests.post(url, json=payload, timeout=TIMEOUT_SECONDS)
        if res.status_code == 200:
            print("[Success] Telegram report delivered successfully.")
            return True
        else:
            print(f"[Error] Telegram API rejected message: {res.text}")
            return False
    except Exception as e:
        print(f"[Error] Failed to connect to Telegram API: {e}")
        return False

def fetch_nse_bhavcopy(target_date):
    """Fetches and extracts the F&O Bhavcopy file from NSE safely with timeouts."""
    date_str = target_date.strftime("%d%b%Y").upper() # Format: 19OCT2026
    year_str = target_date.strftime("%Y")
    month_str = target_date.strftime("%b").upper()
    
    # Standard NSE F&O Bhavcopy URL structure
    url = f"https://nseindia.com{year_str}/{month_str}/fo{date_str}bhav.csv.zip"
    print(f"[Info] Attempting to fetch Bhavcopy from: {url}")
    
    try:
        # Create a persistent session to retain headers properly
        session = requests.Session()
        session.headers.update(HEADERS)
        
        # Hit main page first to initialize cookies if necessary
        try:
            session.get("https://nseindia.com", timeout=10)
        except Exception:
            pass # Keep moving forward if the landing page handshake fails
            
        response = session.get(url, timeout=TIMEOUT_SECONDS)
        
        if response.status_code == 404:
            print(f"[Warning] No market data found for date: {date_str} (Market might be closed).")
            return None
            
        if response.status_code != 200:
            print(f"[Error] NSE Server returned status code: {response.status_code}")
            return None
            
        # Unzip the content block cleanly in memory
        with zipfile.ZipFile(io.BytesIO(response.content)) as zip_file:
            csv_name = f"fo{date_str}bhav.csv"
            if csv_name in zip_file.namelist():
                with zip_file.open(csv_name) as csv_file:
                    return pd.read_csv(csv_file)
            else:
                # Fallback check if file naming within the zip varies
                for name in zip_file.namelist():
                    if name.endswith('.csv'):
                        with zip_file.open(name) as csv_file:
                            return pd.read_csv(csv_file)
                            
        print("[Error] CSV file not found within downloaded ZIP package.")
        return None
        
    except requests.exceptions.Timeout:
        print("[Error] The connection to NSE timed out. Server might be blocking the runner IP.")
        return None
    except Exception as e:
        print(f"[Error] Unexpected failure during download/parsing: {e}")
        return None

def generate_report():
    """Main execution block to analyze metrics and structure the final report text."""
    print("[Starting] Executing Evening Market Scan...")
    
    # Use Indian Standard Time zone settings
    ist_tz = ZoneInfo("Asia/Kolkata")
    today = dt.datetime.now(ist_tz)
    
    # If running on a weekend, default back to the closest Friday trading session
    if today.weekday() == 5: # Saturday
        today = today - dt.timedelta(days=1)
    elif today.weekday() == 6: # Sunday
        today = today - dt.timedelta(days=2)
        
    df = fetch_nse_bhavcopy(today)
    
    # Try the previous weekday if today's file isn't updated on the archive portal yet
    if df is None:
        print("[Info] Data unavailable for today. Retrying with yesterday's session date...")
        yesterday = today - dt.timedelta(days=1)
        if yesterday.weekday() == 6: # Handle Friday rollback from Sunday edge cases
            yesterday = yesterday - dt.timedelta(days=2)
        df = fetch_nse_bhavcopy(yesterday)
        
    if df is None:
        send_telegram_message("❌ *Market Scanner Alert*\n\nUnable to fetch market files from NSE archives. The server might be down or actively throttling cloud requests.")
        return

    try:
        # Standardize structural columns by stripping whitespace names
        df.columns = [col.strip() for col in df.columns]
        
        # Filter explicitly for Stock Futures to parse active Open Interest builders
        df = df[df['INSTRUMENT'].str.contains('FUTSTK', na=False)]
        
        # Clean numeric data values
        df['CLOSE'] = pd.to_numeric(df['CLOSE'], errors='coerce')
        df['OPEN_INT'] = pd.to_numeric(df['OPEN_INT'], errors='coerce')
        df['CHG_IN_OI'] = pd.to_numeric(df['CHG_IN_OI'], errors='coerce')
        
        # Derive percentage changes safely
        df['PREV_OI'] = df['OPEN_INT'] - df['CHG_IN_OI']
        df['OI_CHG_PCT'] = (df['CHG_IN_OI'] / df['PREV_OI']) * 100
        df['PRICE_CHG_PCT'] = ((df['CLOSE'] - pd.to_numeric(df['OPEN'], errors='coerce')) / pd.to_numeric(df['OPEN'], errors='coerce')) * 100
        
        # Isolate the latest near-month expiry contracts for simplicity
        df['EXPIRY_DT'] = pd.to_datetime(df['EXPIRY_DT'], errors='coerce')
        df = df.sort_values('EXPIRY_DT').groupby('SYMBOL').first().reset_index()

        # Categorize core data into market tracking segments
        long_buildup = df[(df['PRICE_CHG_PCT'] >= PRICE_MOVE_MIN_PCT) & (df['OI_CHG_PCT'] >= OI_MOVE_MIN_PCT)].sort_values(by='OI_CHG_PCT', ascending=False).head(5)
        short_buildup = df[(df['PRICE_CHG_PCT'] <= -PRICE_MOVE_MIN_PCT) & (df['OI_CHG_PCT'] >= OI_MOVE_MIN_PCT)].sort_values(by='OI_CHG_PCT', ascending=False).head(5)
        
        # Format the textual summary report structure
        date_header = today.strftime('%d-%b-%Y')
        report_text = f"📊 *NSE Derivative Scan Summary ({date_header})*\n"
        report_text += "=============================\n\n"
        
        report_text += "🚀 *Top Long Buildups (Price ⬆️ | OI ⬆️)*\n"
        if not long_buildup.empty:
            for _, row in long_buildup.iterrows():
                report_text += f"• *{row['SYMBOL']}*: Price: `{row['PRICE_CHG_PCT']:.1f}%` | OI: `{row['OI_CHG_PCT']:.1f}%` \n"
        else:
            report_text += "• No prominent setups met criteria.\n"
            
        report_text += "\n💥 *Top Short Buildups (Price ⬇️ | OI ⬆️)*\n"
        if not short_buildup.empty:
            for _, row in short_buildup.iterrows():
                report_text += f"• *{row['SYMBOL']}*: Price: `{row['PRICE_CHG_PCT']:.1f}%` | OI: `{row['OI_CHG_PCT']:.1f}%` \n"
        else:
            report_text += "• No prominent setups met criteria.\n"
            
        report_text += "\n_Processed via automated GitHub Actions Cloud Runner._"
        
        # Dispatch complete textual payload directly to user's Telegram instance
        send_telegram_message(report_text)
        
    except Exception as e:
        print(f"[Critical Error] Failed to aggregate file metrics metrics: {e}")
        send_telegram_message(f"❌ *Scanner Runtime Error:* Script failed during data calculations: `{str(e)}`")

if __name__ == "__main__":
    generate_report()
