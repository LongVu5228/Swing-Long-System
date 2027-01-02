"""Screener -> Google Sheet handoff for the HTF VPS bot (htf_long_daily.py, not built yet).

The screener's "Upload to Google Sheet" button calls upload(). It REWRITES rows 2+ of the "Entry Sheet" tab of the
HIGH TIGHT FLAGS ENTRY sheet with every ARMED flag (armed_live.json) -- still waiting for R1.
2026-12-03 user decision: armed only. Touched flags (auto-disarmed after a high >= R1 + 1c), hand-disarmed flags and
red (watch-only) patterns are never uploaded. Dead tickers (no daily candle in the last STALE_SESSIONS sessions,
e.g. halted / delisted) are skipped and named in the warnings. No session window: a flag stays until it's disarmed.
The VPS reads the tab once at 09:29:30 ET; it owns everything after that (fills, re-try, positions, History).

Credentials: EP's Google service account key (Files/EP/Automation/New Automation Scripts/credentials.json) is used in
place, never copied. The sheet has to be shared with that service account's email as Editor.
Overrides: HTF_SHEET_ID, HTF_SHEET_CREDENTIALS.
"""
import os
from datetime import datetime, timedelta

import pandas as pd

import screener_data as SD

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", "..", ".."))
SHEET_ID = os.environ.get("HTF_SHEET_ID", "1Yz-ihk_9sqIMx-eryIKcvIPpRVNfcSLyhL6E8Mh8xOk")
CREDS = os.environ.get("HTF_SHEET_CREDENTIALS",
                       os.path.join(ROOT, "Files", "EP", "Automation", "New Automation Scripts", "credentials.json"))
TAB = "Entry Sheet"
COLS = ["Ticker", "R1", "Pattern", "Armed On", "ADR14 %", "Prior Close", "SPY Gate", "Enabled", "Flag ID", "Uploaded At"]
LAST_COL = "J"
STALE_SESSIONS = 5
SHEET_URL = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"
LAST = os.path.join(HERE, "sheet_last_upload.json")     # last successful upload (drives the "NOT SENT" badge)


def next_session(day):
    """The session after `day` (the day the VPS will trade these rows)."""
    return SD.d10(SD.calendar_utils.sessions_from(pd.Timestamp(day).date() + timedelta(days=1), 1)[-1])


def build_rows():
    """The rows the button would write, plus warnings. Nothing is sent."""
    dates = SD.scan_dates()
    latest = dates[-1]
    av = SD.armed_view("live", latest)                  # applies today's fills (traded) and raised R1s first
    trade_day = next_session(latest)
    gate = SD.spy_gate(trade_day)
    stale_cut = dates[-STALE_SESSIONS] if len(dates) >= STALE_SESSIONS else dates[0]
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    warn, rows = [], []
    if not av.get("sheet_ok", True):
        warn.append("could not read the Google Sheet: fills unknown, R1 not raised for new breaks (those are SKIPPED below)")
    today = SD.d10(pd.Timestamp.now())
    last_done = SD.d10(SD.TD[SD.TD < pd.Timestamp(today)][-1]) if (SD.TD < pd.Timestamp(today)).any() else latest
    if latest < last_done:
        warn.append(f"latest scan is {latest} but {last_done} has closed: P123 data not updated yet")
    for it in SD._load("live"):
        st = it.get("status")
        if it.get("pattern") in SD.RED or st != "armed":
            continue
        df = SD.bars_for(it["ticker"], latest)
        if df is None or not len(df):
            warn.append(f"{it['ticker']}: no daily bars -- SKIPPED")
            continue
        if df.date.iloc[-1] < stale_cut:
            warn.append(f"{it['ticker']}: no candle since {df.date.iloc[-1]} (halted / delisted?) -- SKIPPED, disarm it")
            continue
        if df.date.iloc[-1] != latest:
            warn.append(f"{it['ticker']}: last bar {df.date.iloc[-1]}, not {latest}")
        # safety: a break of R1 that wasn't applied yet (sheet unreadable) would send a buy-stop BELOW the price
        if (df[df.date > it["armed_on"]].high >= round(float(it["r1"]) + 0.01, 2)).any():
            warn.append(f"{it['ticker']}: broke R1 {it['r1']} but the fill check didn't run -- SKIPPED")
            continue
        a = SD.adr14(df)
        pc = float(df.close.iloc[-1])
        if a is None:
            warn.append(f"{it['ticker']}: ADR14 missing (VPS will skip it)")
        rows.append([it["ticker"], round(float(it["r1"]), 4), it["pattern"], it["armed_on"],
                     round(a * 100, 2) if a is not None else "", round(pc, 4) if pc is not None else "",
                     "OK" if gate else ("BLOCKED" if gate is False else "UNKNOWN"),
                     "TRUE", it["id"], now])
    rows.sort(key=lambda r: (r[3], r[0]))
    if gate is False:
        warn.append(f"SPY closed below its 200-day: no new entries on {trade_day}")
    return {"rows": rows, "cols": COLS, "warnings": warn, "latest": latest, "trade_day": trade_day,
            "spy_ok": gate, "url": SHEET_URL}


def upload():
    out = build_rows()
    if not os.path.exists(CREDS):
        raise RuntimeError(f"service account key not found: {CREDS}")
    import gspread
    from google.oauth2.service_account import Credentials
    cr = Credentials.from_service_account_file(CREDS, scopes=["https://www.googleapis.com/auth/spreadsheets"])
    ws = gspread.authorize(cr).open_by_key(SHEET_ID).worksheet(TAB)
    head = ws.row_values(1)[:len(COLS)]
    if head != COLS:
        raise RuntimeError(f"Entry Sheet header changed ({head}); expected {COLS}")
    ws.batch_clear([f"A2:{LAST_COL}{max(ws.row_count, 2)}"])
    if out["rows"]:
        ws.update(out["rows"], f"A2:{LAST_COL}{1 + len(out['rows'])}", value_input_option="RAW")
    out["uploaded"] = len(out["rows"])
    out["at"] = datetime.now().isoformat(timespec="seconds")
    import json
    with open(LAST, "w", encoding="utf-8") as fh:
        json.dump({"at": out["at"], "trade_day": out["trade_day"], "latest": out["latest"], "rows": out["uploaded"]}, fh)
    return out


def status():
    """Has the sheet been sent for the next trade day? (trade day = the session after the latest scan in the data)"""
    import json
    trade_day = next_session(SD.scan_dates()[-1])
    last = None
    if os.path.exists(LAST):
        with open(LAST, encoding="utf-8") as fh:
            last = json.load(fh)
    return {"trade_day": trade_day, "sent": bool(last and last.get("trade_day") == trade_day), "last": last}


if __name__ == "__main__":
    import json
    import sys
    r = upload() if "--send" in sys.argv else build_rows()
    print(json.dumps({k: v for k, v in r.items() if k != "rows"}, indent=1, default=str))
    for x in r["rows"]:
        print(x)
