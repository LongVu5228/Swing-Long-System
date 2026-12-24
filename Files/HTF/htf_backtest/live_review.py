"""Score the LIVE screener's arms with the FINAL rules, as if every one had been traded (2026-12-24).

Input: Advanced Backtesting/local_recorder/armed_live.json (the user's live arms; watch-only items skipped).
Per arm, the FINAL strategy (HTF_Strategy_FINAL.md), same engine as sameday_retry.py / mgmt.py:
  entry   30m: from the session after armed_on, 15 sessions, buy-stop max(R1, 30m OR high) + 1c
  stop    fill x (1 - 0.75 ADR14);  ref partial ladder (+20..+50%, 10% each), BE after the first; core exits on the 20SMA touch
  SPY     no entry on a day after SPY closed below its 200d SMA
  re-try  one, after a loss: later that session (30m trigger), else the next 10 sessions (rule C)
  losses  counted at R - 0.3 (slippage cushion), as in the FINAL stats
Still-open trades are marked at the last daily close (realized partials + the rest at that close).
Minute bars: Massive (free plan is fine: 5 calls/min, throttled), cached in backtest_data/live_minute/.
Daily bars: the all-stock store (market_store).

    ../../.venv/Scripts/python.exe -m htf_backtest.live_review [--touched-only]
"""
import argparse
import json
import os
from datetime import date

import numpy as np
import pandas as pd

from . import config, entry as E, market_store, minute_bars as mb, partials as P, stops
from .mgmt import REENTRY_MAX_SESSIONS, WINDOW, _nth_session_after
from .sameday_retry import _sameday_entry
from ep_backtest import config as ep_config, exits

ARMED = os.path.join(config.HTF_DIR, "Advanced Backtesting", "local_recorder", "armed_live.json")
CACHE = os.path.join(config.DATA_DIR, "live_minute")
OUT = os.path.join(config.HTF_DIR, "backtest_outputs", "live_review.csv")
LOSS_EXTRA = 0.3


def minutes(ticker, start, end):
    p = os.path.join(CACHE, f"{ticker}_{start:%Y%m%d}_{end:%Y%m%d}.parquet")
    if os.path.exists(p):
        return pd.read_parquet(p)
    df = mb.fetch_minute_range(ticker, start.isoformat(), end.isoformat())
    os.makedirs(CACHE, exist_ok=True)
    if len(df):
        df.to_parquet(p, index=False)
    return df


def spy_ok():
    s = market_store.read_ticker("SPY")
    s["sma200"] = s.close.rolling(200).mean()
    ok = (s.close > s.sma200).shift(1)              # PRIOR close vs its 200d
    return dict(zip(pd.to_datetime(s.date).dt.date, ok))


def trade(ticker, ent, mdf, daily):
    price = stops.stop_price("0.75adr", ent, daily)
    if price is None or price >= ent.entry_fill:
        return {"status": "INVALID_STOP"}
    mdf_e = mdf[mdf.session_date >= ent.entry_session_date]
    sess = sorted(mdf_e.session_date.unique())
    r = P.simulate(ticker, ent, stops.as_ep_stop_type(price, ent.entry_fill), "20ma_touch", P.PartialCfg(), mdf_e, daily, sess)
    risk = ent.entry_fill - price
    out = {"entry_date": ent.entry_session_date, "fill": ent.entry_fill, "stop": round(price, 4),
           "stop_pct": round((1 - price / ent.entry_fill) * 100, 2), "status": r.status, "n_sales": r.n_sales}
    if r.status == "OK":
        ts = r.last_sale_timestamp
        out.update(R=r.realized_R, exit_date=ts.date() if hasattr(ts, "date") else ts, open=False, exit_ts=ts)
    elif r.status == "STILL_OPEN_AT_DATA_END":
        last = float(daily.close.iloc[-1])
        sold = sum(s.pct_of_original for s in r.sales)
        R = (sum(s.pct_of_original * (s.price - ent.entry_fill) for s in r.sales) + (1 - sold) * (last - ent.entry_fill)) / risk
        out.update(R=R, exit_date=None, open=True, n_sales=len(r.sales))
    return out


def one(a, spy, dmap, today):
    t, r1, conf = a["ticker"], float(a["r1"]), date.fromisoformat(a["armed_on"])
    row = {"ticker": t, "armed_on": conf, "r1": r1, "pattern": a.get("pattern"), "live_status": a["status"],
           "touched_on": a.get("touched_on")}
    d = dmap.get(t)
    if d is None or d.empty:
        return {**row, "result": "NO_DAILY"}
    d = d.copy()
    d["date"] = pd.to_datetime(d.date).dt.date
    daily = exits.add_sma10(d[["date", "open", "high", "low", "close", "volume"]])
    mdf = minutes(t, conf, today)
    if mdf.empty:
        return {**row, "result": "NO_MINUTE"}
    win_end = _nth_session_after(conf, WINDOW - 1)
    # SPY gate: walk the window, skipping blocked sessions
    start, trades = conf, []
    for attempt in (1, 2):
        end = win_end if attempt == 1 else max(win_end, _nth_session_after(trades[-1]["exit_date"], REENTRY_MAX_SESSIONS))
        ent = None
        if attempt == 2:                                           # rule C: later the same session first
            x = trades[-1]
            if spy.get(x["exit_date"], False):
                se = _sameday_entry(mdf, r1, x["exit_date"], pd.Timestamp(x["exit_ts"]))
                ent = se
        s = start
        while ent is None:
            e = E.find_entry("30m", mdf, daily, r1, s, end)
            if e.entry_status != ep_config.STATUS_VALID_TRADE:
                break
            if spy.get(e.entry_session_date, False):
                ent = e
            else:
                s = e.entry_session_date                           # blocked day: look from the next session
        if ent is None:
            break
        tr = trade(t, ent, mdf, daily)
        if "R" not in tr:
            break
        tr["attempt"] = attempt
        trades.append(tr)
        if tr["open"] or tr["R"] >= 0:
            break
        start = tr["exit_date"]
    if not trades:
        return {**row, "result": "NO_FILL"}
    out = dict(row, result="TRADED", n_trades=len(trades))
    for k, tr in enumerate(trades, 1):
        for key in ("entry_date", "fill", "stop", "stop_pct", "R", "open", "exit_date", "n_sales"):
            out[f"t{k}_{key}"] = tr.get(key)
    return out


def score(R, is_open):
    return np.where((~is_open) & (R < 0), R - LOSS_EXTRA, R)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--touched-only", action="store_true")
    a = ap.parse_args()
    mb._throttle["free"] = True
    arms = [x for x in json.load(open(ARMED, encoding="utf-8"))
            if x["status"] != "watch" and x.get("was") != "watch" and x.get("r1")]
    if a.touched_only:
        arms = [x for x in arms if x["status"] == "touched"]
    today = date.today()
    spy = spy_ok()
    dmap = market_store.read_many([x["ticker"] for x in arms])
    print(f"{len(arms)} arms, {sum(x['status'] == 'touched' for x in arms)} touched", flush=True)
    rows = []
    for gate, sp in (("spy_gate", spy), ("no_gate", {k: True for k in spy})):
        for i, x in enumerate(arms, 1):
            try:
                rows.append({"variant": gate, **one(x, sp, dmap, today)})
            except Exception as exc:  # noqa: BLE001
                rows.append({"variant": gate, "ticker": x["ticker"], "armed_on": x["armed_on"], "result": f"ERROR {exc}"})
            if i % 10 == 0:
                print(f"{gate} {i}/{len(arms)}", flush=True)
    r = pd.DataFrame(rows)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    r.to_csv(OUT, index=False)
    print(r.groupby("variant").result.value_counts().to_dict())
    print(f"saved {OUT}")


if __name__ == "__main__":
    main()
