"""
Download the data for the EP events the candidate builder wrongly dropped (survivorship leak, found 2026-11-24).

They passed gap >= 5%, ADR >= 2% and $10M liquidity but had no market cap, because
Scripts/build_benzinga_candidate_list.py asked Massive for TODAY's share count (nothing for delisted names).
Pulled 2026-12-11, before the 20-year Massive plan ended (2026-12-13).

Per event (ticker, D0 = reaction_date), all under data_cache/missing_events/:
  daily/<SYMBOL>.parquet         adjusted daily bars, 2010 -> today or delisting. NOTE: a reused symbol holds BOTH
                                 companies; stop at the first long gap in dates after D0.
  minute/<TICKER>_<D0>.parquet   1-min regular-session bars D0..D+7 (same window + columns as minute_bars.py)
  events.csv                     one row per event: symbol used, share count ON the event date, checks, status
Checks: gap recomputed from the daily bars must match the candidate file's gap_pct (right company, right day);
the minute bars' D0 open/close must match the daily bar.
Failed calls are never cached, so re-running only retries what is missing. Existing EP caches are not touched.

Run from Files/EP/Backtesting:
    ../../../.venv/Scripts/python.exe -m ep_backtest.pull_missing_events --test 12
    ../../../.venv/Scripts/python.exe -m ep_backtest.pull_missing_events --workers 8
"""

import argparse
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date

import pandas as pd
import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter

from . import calendar_utils, config

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", ".."))
load_dotenv(os.path.join(REPO, ".env"))
KEY = os.environ.get("MASSIVE_API_KEY") or os.environ.get("POLYGON_API_KEY")
BASE = "https://api.polygon.io"
SRC = os.path.join(REPO, "Files", "EP", "Data Pulls", "Benzinga EP Candidates - Full History.xlsx")
OUT = os.path.join(HERE, "..", "data_cache", "missing_events")
DAILY, MINUTE = os.path.join(OUT, "daily"), os.path.join(OUT, "minute")
MANIFEST = os.path.join(OUT, "events.csv")

S = requests.Session()
S.headers["Authorization"] = f"Bearer {KEY}"      # header, so the key can never show up in an error's URL
S.mount("https://", HTTPAdapter(pool_connections=20, pool_maxsize=20))


ALIAS = {"LAB": "FLDM", "CEIN": "CEI"}      # renames the resolver misses (Fluidigm, Camber Energy)


class PullError(Exception):
    """The call did not get an answer -- different from 'Massive has no data'."""


def get(url, params=None):
    why = ""
    for k in range(8):
        try:
            r = S.get(url, params=params, timeout=60)
        except requests.exceptions.RequestException as e:
            why = type(e).__name__
            time.sleep(min(2 ** k, 30))
            continue
        if r.status_code == 404:
            return None
        if r.status_code == 429 or r.status_code >= 500:
            why = f"HTTP {r.status_code}"
            time.sleep(min(2 ** (k + 1), 30))
            continue
        if r.status_code != 200:
            raise PullError(f"HTTP {r.status_code}")
        return r.json()
    raise PullError(why)


def aggs(sym, span, a, b):
    url, params, rows = f"{BASE}/v2/aggs/ticker/{sym}/range/1/{span}/{a}/{b}", {"adjusted": "true", "sort": "asc", "limit": 50000}, []
    while url:
        d = get(url, params)
        if not d:
            break
        rows += d.get("results") or []
        url, params = d.get("next_url"), None
    df = pd.DataFrame(rows, columns=["t", "o", "h", "l", "c", "v", "vw"])
    df = df.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume", "vw": "vwap"})
    df["dt"] = pd.to_datetime(df.t, unit="ms", utc=True)
    return df


def save(df, path):
    tmp = f"{path}.{threading.get_ident()}.tmp"
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)


_locks, _guard = {}, threading.Lock()


def daily(sym):
    with _guard:
        lock = _locks.setdefault(sym, threading.Lock())
    with lock:
        p = os.path.join(DAILY, f"{sym}.parquet")
        if os.path.exists(p):
            return pd.read_parquet(p)
        df = aggs(sym, "day", "2010-01-01", date.today().isoformat())
        df["date"] = df.dt.dt.tz_convert(config.ET).dt.date
        df = df[["date", "open", "high", "low", "close", "volume", "vwap"]]
        if len(df):
            save(df, p)
        return df


def minute(ticker, sym, d0):
    p = os.path.join(MINUTE, f"{ticker}_{d0}.parquet")
    if os.path.exists(p):
        return pd.read_parquet(p)
    ses = calendar_utils.sessions_from(d0, config.MAX_ENTRY_DAY_OFFSET + 1)
    df = aggs(sym, "minute", ses[0].isoformat(), ses[-1].isoformat())
    df["dt_et"] = df.dt.dt.tz_convert(config.ET)
    t = df.dt_et.dt.strftime("%H:%M")
    df = df[(t >= "09:30") & (t < "16:00")].copy()
    df["session_date"] = df.dt_et.dt.date
    df = df[["dt_et", "session_date", "open", "high", "low", "close", "volume", "vwap"]].reset_index(drop=True)
    if len(df):
        save(df, p)
    return df


def gap_on(df, d0):
    """(gap %, D0 bar) or (None, None)."""
    i = df.index[df.date == d0]
    if not len(i) or i[0] == 0:
        return None, None
    return (df.open[i[0]] / df.close[i[0] - 1] - 1) * 100, df.loc[i[0]]


def one(ev):
    out = dict(ev)
    d0 = date.fromisoformat(ev["reaction_date"])
    try:
        sym, df = ev["ticker"], daily(ev["ticker"])
        gap, bar = gap_on(df, d0)
        if gap is None or abs(gap - ev["gap_pct"]) > 0.5:        # renamed: use what it traded as on D0
            from build_v2_features import resolve_historical_ticker
            alt = ALIAS.get(sym) or resolve_historical_ticker(sym, d0)
            if alt != sym:
                df2 = daily(alt)
                g2, b2 = gap_on(df2, d0)
                if g2 is not None and (gap is None or abs(g2 - ev["gap_pct"]) < abs(gap - ev["gap_pct"])):
                    sym, df, gap, bar = alt, df2, g2, b2
        out.update(symbol_used=sym, gap_recomputed=gap, daily_bars=len(df), last_daily=df.date.max() if len(df) else None)
        if bar is None:
            return {**out, "status": "NO_DAILY"}
        ref = (get(f"{BASE}/v3/reference/tickers/{sym}", {"date": ev["reaction_date"]}) or {}).get("results") or {}
        out.update(ref_name=ref.get("name"), ref_type=ref.get("type"), ref_shares_weighted=ref.get("weighted_shares_outstanding"),
                   ref_shares_class=ref.get("share_class_shares_outstanding"), ref_market_cap=ref.get("market_cap"))
        m = minute(ev["ticker"], sym, d0)
        day = m[m.session_date == d0]
        out.update(minute_bars=len(m), minute_sessions=m.session_date.nunique())
        if day.empty:
            return {**out, "status": "NO_MINUTE"}
        out["open_diff_pct"] = (day.open.iloc[0] / bar.open - 1) * 100
        out["close_diff_pct"] = (day.close.iloc[-1] / bar.close - 1) * 100
        out["high_diff_pct"] = (day.high.max() / bar.high - 1) * 100
        bad = [n for n, x in [("GAP", abs(gap - ev["gap_pct"]) > 0.5), ("PRICE", abs(out["close_diff_pct"]) > 2)] if x]
        out["status"] = "CHECK_" + "_".join(bad) if bad else "OK"
    except Exception as e:  # noqa: BLE001 -- one event must not stop the run; not cached, so a re-run retries it
        out["status"] = f"ERROR {type(e).__name__} {e if isinstance(e, PullError) else ''}".strip()
    return out


def missing_events():
    d = pd.read_excel(SRC)
    n = {c: pd.to_numeric(d[c], errors="coerce") for c in
         ["gap_pct", "adr14", "dollar_volume_proxy_30d", "pre_gap_market_cap"]}
    x = d[(n["gap_pct"] >= 5) & (n["adr14"] >= 2) & (n["dollar_volume_proxy_30d"] >= 1e7) & n["pre_gap_market_cap"].isna()]
    x = x[["ticker", "company_name", "release_date", "release_time", "release_timing", "reaction_date",
           "gap_pct", "adr14", "dollar_volume_proxy_30d"]].copy()
    x["gap_pct"] = x.gap_pct.astype(float)
    x["reaction_date"] = x.reaction_date.astype(str).str[:10]
    return x.drop_duplicates(["ticker", "reaction_date"]).sort_values(["reaction_date", "ticker"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", type=int, default=0, help="N events spread across the years")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    if not KEY:
        sys.exit("MASSIVE_API_KEY / POLYGON_API_KEY not found in the repo-root .env")
    sys.path.insert(0, os.path.join(REPO, "Scripts"))
    os.chdir(REPO)
    import build_v2_features  # noqa: F401 -- imported once, before the threads
    for p in (DAILY, MINUTE):
        os.makedirs(p, exist_ok=True)
    ev = missing_events()
    print(f"{len(ev)} missing events, {ev.ticker.nunique()} tickers", flush=True)
    if a.test:
        ev = ev.iloc[:: max(1, len(ev) // a.test)].head(a.test)
    rows, t0 = [], time.time()
    with ThreadPoolExecutor(a.workers) as ex:
        for f in as_completed([ex.submit(one, e) for e in ev.to_dict("records")]):
            rows.append(f.result())
            if len(rows) % 200 == 0:
                print(f"{len(rows)}/{len(ev)}  {time.time() - t0:.0f}s", flush=True)
    r = pd.DataFrame(rows).sort_values(["reaction_date", "ticker"])
    r.to_csv(MANIFEST if not a.test else MANIFEST.replace(".csv", "_test.csv"), index=False)
    print(f"{time.time() - t0:.0f}s", r.status.value_counts().to_dict())
    if a.test:
        print(r.drop(columns=["release_date", "release_time", "release_timing", "adr14"]).to_string())


if __name__ == "__main__":
    main()
