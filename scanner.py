# ===== EVENING SCANNER for GitHub Actions (NSE F&O Stocks) =====
# Fixed version with corrected domain extensions and robust fallback logic.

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
PRICE_MOVE_MIN_PCT = 1.0   
OI_MOVE_MIN_PCT = 3.0      

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
    'Connection': 'keep-alive'
}
TIMEOUT_SECONDS = 20

def send_telegram_message(text_content):
    bot_token = os.environ.get("TELEGRAM_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    
    if not bot_token or not chat_id:
        print("[Error] Missing TELEGRAM_TOKEN or TELEGRAM_CHAT_ID variables.")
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
    date_str = target_date.strftime("%d%b%Y").upper() 
    year_str = target_date.strftime("%Y")
    month_str = target_date.strftime("%b").upper()
    
    # CORRECTED URL STRUCTURE
    url = f"https://nseindia.com{year_str}/{month_str}/fo{date_str}bhav.csv.zip"
    print(f"[Info] Attempting to fetch Bhavcopy from: {url}")
    
    try:
        session = requests.Session()
        session.headers.update(HEADERS)
        
        response = session.get(url, timeout=TIMEOUT_SECONDS)
        
        if response.status_code == 404:
            print(f"[Warning] No market data found for date: {date_str}")
            return None
            
        if response.status_code != 200:
            print(f"[Error] NSE Server returned status code: {response.status_code}")
            return None
            
        with zipfile.ZipFile(io.BytesIO(response.content)) as zip_file:
            for name in zip_file.namelist():
                if name.endswith('.csv'):
                    with zip_file.open(name) as csv_file:
                        return pd.read_csv(csv_file)
                            
        return None
        
    except Exception as e:
        print(f"[Error] Failed to download or parse from NSE: {e}")
        return None

def generate_report():
    print("[Starting] Executing Evening Market Scan...")
    ist_tz = ZoneInfo("Asia/Kolkata")
    today = dt.datetime.now(ist_tz)
    
    # Try getting today's data first
    df = fetch_nse_bhavcopy(today)
    
    # Fallback routine: systematically look back day by day until a valid trading session file is found
    lookback = 1
    while df is None and lookback <= 7:
        check_date = today - dt.timedelta(days=lookback)
        if check_date.weekday() < 5:  # Skip weekends (Saturday/Sunday)
            print(f"[Info] Data unavailable. Retrying with session date: {check_date.strftime('%d-%b-%Y')}...")
            df = fetch_nse_bhavcopy(check_date)
            if df is not None:
                today = check_date
                break
        lookback += 1
        
    if df is None:
        send_telegram_message("❌ *Market Scanner Alert*\n\nUnable to find recent market files from NSE archives.")
        return

    try:
        df.columns = [col.strip() for col in df.columns]
        df = df[df['INSTRUMENT'].str.contains('FUTSTK', na=False)]
        
        df['CLOSE'] = pd.to_numeric(df['CLOSE'], errors='coerce')
        df['OPEN_INT'] = pd.to_numeric(df['OPEN_INT'], errors='coerce')
        df['CHG_IN_OI'] = pd.to_numeric(df['CHG_IN_OI'], errors='coerce')
        
        df['PREV_OI'] = df['OPEN_INT'] - df['CHG_IN_OI']
        df['OI_CHG_PCT'] = (df['CHG_IN_OI'] / df['PREV_OI']) * 100
        df['PRICE_CHG_PCT'] = ((df['CLOSE'] - pd.to_numeric(df['OPEN'], errors='coerce')) / pd.to_numeric(df['OPEN'], errors='coerce')) * 100
        
        df = df.sort_values('EXPIRY_DT').groupby('SYMBOL').first().reset_index()

        long_buildup = df[(df['PRICE_CHG_PCT'] >= PRICE_MOVE_MIN_PCT) & (df['OI_CHG_PCT'] >= OI_MOVE_MIN_PCT)].sort_values(by='OI_CHG_PCT', ascending=False).head(5)
        short_buildup = df[(df['PRICE_CHG_PCT'] <= -PRICE_MOVE_MIN_PCT) & (df['OI_CHG_PCT'] >= OI_MOVE_MIN_PCT)].sort_values(by='OI_CHG_PCT', ascending=False).head(5)
        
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
        
        send_telegram_message(report_text)
        
    except Exception as e:
        print(f"[Critical Error] Failed to aggregate file metrics: {e}")
        send_telegram_message(f"❌ *Scanner Runtime Error:* Script failed: `{str(e)}`")

if __name__ == "__main__":
    generate_report()
