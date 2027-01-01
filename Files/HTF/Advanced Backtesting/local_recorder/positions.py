"""Screener "Live positions" tab (2026-12-24): open HTF positions + closed trades, read from the HTF Google Sheet.

Source: the "Current Positions" and "History" tabs of the HIGH TIGHT FLAGS ENTRY sheet (sheet_upload.SHEET_ID), which
the VPS bot writes (one row per open position; History gets one row per trade). Read-only here: nothing is written.
Everything the sheet doesn't have is worked out from the screener's own daily bars (latest close, 20-day SMA) and the
FINAL rules (HTF_Strategy_FINAL.md): partials = 10% of the original shares at +20 / +27.5 / +35 / +42.5 / +50%, stop to
breakeven after the first, the rest (core, 50%) sells on the first intraday touch of the 20-day SMA.
Partials already taken are counted from (original - remaining) shares; their $ assume a fill AT the level ("est.").
Next earnings: a known future date if the local Benzinga file has one, else the last report + 91 days ("est.").
The sheet is re-read at most once a minute (?refresh=1 forces it).
"""
import re
import threading
import time
from datetime import date

import pandas as pd

import screener_data as SD

LADDER = [0.20, 0.275, 0.35, 0.425, 0.50]
PARTIAL_PCT, CORE_PCT = 0.10, 0.50
EARN_WARN_SESSIONS = 10
_CACHE = {"at": 0.0, "data": None, "err": None}
_LOCK = threading.Lock()


def _num(x):
    """'$1,234.50' / '12.5%' / '' -> float or None."""
    if x is None:
        return None
    s = re.sub(r"[$,%\s]", "", str(x))
    try:
        return float(s)
    except ValueError:
        return None


def _rows(ws):
    vals = ws.get_all_values()
    if not vals:
        return []
    head = [h.strip() for h in vals[0]]
    out = []
    for v in vals[1:]:
        r = {h: (v[i].strip() if i < len(v) else "") for i, h in enumerate(head) if h}
        if r.get("Ticker"):
            out.append(r)
    return out


def read_sheet(refresh=False):
    """(current rows, history rows, read-at) from the sheet; cached 60 s."""
    with _LOCK:
        if not refresh and _CACHE["data"] is not None and time.time() - _CACHE["at"] < 60:
            return _CACHE["data"]
        import gspread
        from google.oauth2.service_account import Credentials
        import sheet_upload
        cr = Credentials.from_service_account_file(sheet_upload.CREDS,
                                                   scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
        sh = gspread.authorize(cr).open_by_key(sheet_upload.SHEET_ID)
        data = (_rows(sh.worksheet("Current Positions")), _rows(sh.worksheet("History")),
                time.strftime("%Y-%m-%d %H:%M:%S"))
        _CACHE.update(at=time.time(), data=data)
        return data


def _sessions_between(a, b):
    """Trading sessions after a, up to and including b (0 = entered on the latest session)."""
    return int(((SD.TD > pd.Timestamp(a)) & (SD.TD <= pd.Timestamp(b))).sum())


def _next_earnings(ticker, asof):
    ds = SD.earnings(ticker)
    fut = [d for d in ds if d > asof]
    if fut:
        return fut[0], False
    past = [d for d in ds if d <= asof]
    if not past:
        return None, False
    est = pd.Timestamp(past[-1]) + pd.Timedelta(days=91)
    while est <= pd.Timestamp(asof):
        est += pd.Timedelta(days=91)
    return SD.d10(est), True


def position(r, asof, account):
    t = r["Ticker"].upper()
    entry, sh0 = _num(r.get("Entry Price")), _num(r.get("Shares (Orig)"))
    risk_usd, rem = _num(r.get("R Risk Amount ($)")), _num(r.get("Shares Remaining"))
    stop = _num(r.get("Stop Price"))
    out = {"ticker": t, "flag_id": r.get("Flag ID"), "pattern": r.get("Pattern"), "try": r.get("Try #"),
           "entry_date": (r.get("Entry Date") or "")[:10], "entry": entry, "shares0": sh0, "shares": rem,
           "risk_usd": risk_usd, "stop": stop, "stop_status": r.get("Stop Status"), "problems": []}
    if not entry or not sh0:
        out["problems"].append("Entry Price / Shares (Orig) missing on the sheet")
        return out
    if rem is None:
        rem = sh0
        out["shares"] = rem
    if not risk_usd and stop:
        risk_usd = sh0 * (entry - stop)
        out["risk_usd"] = risk_usd
    df = SD.bars_for(t, asof)
    last = sma20 = last_day = None
    if df is not None and len(df):
        last, last_day = float(df.close.iloc[-1]), df.date.iloc[-1]
        if len(df) >= 20:
            sma20 = float(df.close.tail(20).mean())
    else:
        out["problems"].append("no daily bars")
    each = round(sh0 * PARTIAL_PCT)
    core = sh0 - each * len(LADDER)
    sold = max(0.0, sh0 - rem)
    n_done = min(len(LADDER), int(round(sold / each))) if each else 0
    levels = [{"pct": p, "price": round(entry * (1 + p), 2), "shares": each, "done": i < n_done}
              for i, p in enumerate(LADDER)]
    nxt = next((x for x in levels if not x["done"]), None)
    if df is not None and len(df) and out["entry_date"]:
        hi = df[df.date >= out["entry_date"]].high.max()
        missed = [x for x in levels if not x["done"] and hi >= x["price"]]
        if missed:
            out["problems"].append(f"high {hi:.2f} reached the +{missed[0]['pct'] * 100:g}% partial but the sheet shows "
                                   f"no shares sold for it: check the fill")
    realized = sum(x["shares"] * (x["price"] - entry) for x in levels if x["done"])
    unreal = rem * (last - entry) if last is not None else None
    pl = realized + unreal if unreal is not None else None
    if n_done == 0:
        status = f"Waiting for 1st partial: +20% @ {levels[0]['price']:.2f}"
        phase = "initial"
    elif nxt:
        status = f"Stop at breakeven · next partial +{nxt['pct'] * 100:g}% @ {nxt['price']:.2f}"
        phase = "partials"
    else:
        status = "All partials taken · core rides the 20-day SMA"
        phase = "core"
    en, est = _next_earnings(t, asof)
    en_s = _sessions_between(asof, en) if en else None
    out.update(
        last=last, last_day=last_day, sma20=sma20, days_on=_sessions_between(out["entry_date"], asof) if out["entry_date"] else None,
        status=status, phase=phase, levels=levels, next_level=nxt, partials_done=n_done,
        core_shares=core, core_left=min(rem, core), partial_shares_left=max(0.0, rem - core),
        realized_est=realized, unrealized=unreal, pl_usd=pl, pl_R=(pl / risk_usd) if pl is not None and risk_usd else None,
        unreal_pct=(last / entry - 1) if last else None,
        value=rem * last if last else None, pct_account=(rem * last / account) if last and account else None,
        open_risk=max(0.0, rem * (last - stop)) if last is not None and stop else None,
        dist_stop=(last / stop - 1) if last and stop else None,
        dist_sma20=(last / sma20 - 1) if last and sma20 else None,
        earnings_next=en, earnings_est=est, earnings_sessions=en_s,
        earnings_warn=en_s is not None and en_s <= EARN_WARN_SESSIONS)
    return out


def closed(r):
    t = (r.get("Ticker") or "").upper()
    e, x = (r.get("Entry Date") or "")[:10], (r.get("Exit Date") or "")[:10]
    return {"ticker": t, "pattern": r.get("Pattern"), "try": r.get("Try #"), "entry_date": e, "exit_date": x,
            "entry": _num(r.get("Entry Price")), "shares0": _num(r.get("Shares (Orig)")), "risk_usd": _num(r.get("R Risk Amount ($)")),
            "reason": r.get("Exit Reason"), "pl_usd": _num(r.get("Realized P&L ($)")), "R": _num(r.get("Realized R")),
            "days": _sessions_between(e, x) if e and x else None}


def build(cur_rows, hist_rows, read_at, asof=None):
    asof = asof or SD.scan_dates()[-1]
    acct = SD.settings().get("account") or 0
    pos = [position(r, asof, acct) for r in cur_rows]
    done = [closed(r) for r in hist_rows if (r.get("Exit Date") or "").strip()]
    done.sort(key=lambda d: d["exit_date"], reverse=True)
    s = lambda k: sum(p[k] for p in pos if p.get(k) is not None)
    R = [d["R"] for d in done if d["R"] is not None]
    return {"asof": asof, "read_at": read_at, "account": acct, "positions": pos, "closed": done,
            "totals": {"n": len(pos), "value": s("value"), "open_risk": s("open_risk"), "risk_usd": s("risk_usd"),
                       "pl_usd": s("pl_usd"), "pl_R": s("pl_R"), "earn_warn": sum(1 for p in pos if p.get("earnings_warn")),
                       "closed_n": len(done), "closed_R": sum(R), "closed_usd": sum(d["pl_usd"] or 0 for d in done),
                       "closed_wins": sum(1 for x in R if x > 0)}}


def view(refresh=False):
    cur, hist, at = read_sheet(refresh)
    return build(cur, hist, at)
