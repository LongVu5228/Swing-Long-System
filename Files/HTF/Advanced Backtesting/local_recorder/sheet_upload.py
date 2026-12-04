"""Screener -> Google Sheet handoff for the HTF VPS bot (htf_long_daily.py, not built yet).

The screener's "Upload to Google Sheet" button calls upload(). It REWRITES rows 2+ of the "Entry Sheet" tab of the
HIGH TIGHT FLAGS ENTRY sheet with every live flag (armed_live.json):
  ARMED   = still waiting for R1
  TOUCHED = auto-disarmed after touching R1, kept for 30 days (the VPS trigger is max(R1, 30-min high) + 1c, so a
            touch is not a fill); hand-disarmed flags and red (watch-only) patterns are never uploaded.
No session window (dropped 2026-12-03): a flag stays until it is disarmed by hand or ages out of the 30 days.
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
COLS = ["Ticker", "R1", "Pattern", "Armed On", "State", "Touched On", "ADR14 %", "Prior Close", "SPY Gate",
        "Enabled", "Flag ID", "Uploaded At"]
LAST_COL = "L"
TOUCHED_DAYS = 30
SHEET_URL = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"


def next_session(day):
    """The session after `day` (the day the VPS will trade these rows)."""
    return SD.d10(SD.calendar_utils.sessions_from(pd.Timestamp(day).date() + timedelta(days=1), 1)[-1])


def build_rows():
    """The rows the button would write, plus warnings. Nothing is sent."""
    dates = SD.scan_dates()
    latest = dates[-1]
    SD.armed_view("live", latest)                       # applies today's auto-disarms (status "touched") first
    trade_day = next_session(latest)
    gate = SD.spy_gate(trade_day)
    cut = SD.d10(pd.Timestamp(latest) - pd.Timedelta(days=TOUCHED_DAYS))
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    warn, rows = [], []
    today = SD.d10(pd.Timestamp.now())
    last_done = SD.d10(SD.TD[SD.TD < pd.Timestamp(today)][-1]) if (SD.TD < pd.Timestamp(today)).any() else latest
    if latest < last_done:
        warn.append(f"latest scan is {latest} but {last_done} has closed: P123 data not updated yet")
    for it in SD._load("live"):
        st = it.get("status")
        if it.get("pattern") in SD.RED or st not in ("armed", "touched"):
            continue
        if st == "touched" and (it.get("touched_on") or "") < cut:
            continue
        df = SD.bars_for(it["ticker"], latest)
        a = SD.adr14(df) if df is not None else None
        pc = float(df.close.iloc[-1]) if df is not None and len(df) else None
        if df is None or not len(df):
            warn.append(f"{it['ticker']}: no daily bars")
        elif df.date.iloc[-1] != latest:
            warn.append(f"{it['ticker']}: last bar {df.date.iloc[-1]}, not {latest}")
        if a is None:
            warn.append(f"{it['ticker']}: ADR14 missing (VPS will skip it)")
        rows.append([it["ticker"], round(float(it["r1"]), 4), it["pattern"], it["armed_on"],
                     "TOUCHED" if st == "touched" else "ARMED", it.get("touched_on") or "",
                     round(a * 100, 2) if a is not None else "", round(pc, 4) if pc is not None else "",
                     "OK" if gate else ("BLOCKED" if gate is False else "UNKNOWN"),
                     "TRUE", it["id"], now])
    rows.sort(key=lambda r: (r[4] != "ARMED", r[3], r[0]))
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
    return out


if __name__ == "__main__":
    import json
    import sys
    r = upload() if "--send" in sys.argv else build_rows()
    print(json.dumps({k: v for k, v in r.items() if k != "rows"}, indent=1, default=str))
    for x in r["rows"]:
        print(x)
