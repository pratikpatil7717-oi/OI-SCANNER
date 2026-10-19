
name: Evening scan

on:
  schedule:
    - cron: "37 14 * * 1-5"   # 20:07 India time, Monday to Friday (GitHub schedules use UTC)
  workflow_dispatch:           # adds a "Run workflow" button so you can test by hand

jobs:
  scan:
    runs-on: ubuntu-latest
    timeout-minutes: 75
    steps:
      - uses: actions/checkout@v6

      - uses: actions/setup-python@v6
        with:
          python-version: "3.12"

      - name: Install libraries
        run: pip install pandas numpy requests yfinance

      - name: Run the scanner
        run: python scanner.py
        env:
          TELEGRAM_TOKEN: ${{ secrets.TELEGRAM_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
          USE_LATEST: ${{ github.event_name == 'workflow_dispatch' && '1' || '0' }}
