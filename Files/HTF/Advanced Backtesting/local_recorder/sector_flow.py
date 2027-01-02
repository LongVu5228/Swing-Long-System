"""Sector / industry money flow for the screener's Bubbles view (2027-01-01).

Every liquid US stock in the all-stock daily store (close >= $1, 20-day average dollar volume >= $1M, in the SEC ticker
list) gets its SEC SIC sector + industry. Per day and per sector (then per industry inside a sector):
  m1  = median 1-month return (21 sessions) minus the median of ALL stocks that day   -> x axis ("vs the market")
  w1  = median 1-week return (5 sessions) minus the all-stock median                  -> y axis
  up  = share of members up over the week (breadth)
  tg  = how many of its tickers were on Today + Grads that day (on a Today list in the last 63 scan days) -> bubble size
  new = fresh entries in the last 5 scan days (on Today, not on Today in the 20 scan days before)          -> color

Sectors: one SEC submissions request per company, cached 180 days in backtest_data/sec/subs (shared with
sec_fundamentals). First run ~10 min at 8 requests/s; later runs only pull new listings.

    python sector_flow.py            # pull missing SIC codes, print today's sector table
"""
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sec_fundamentals as SF  # noqa: E402

DATA = os.path.join(SF.HTF, "backtest_data")
STORE = os.path.join(DATA, "market_daily")
SECTORS_FILE = os.path.join(SF.OUT_DIR, "sectors_all.json")
MIN_PX, MIN_DV, MIN_IND = 1.0, 1e6, 5         # liquidity gate; industries need >= 5 stocks to get a bubble
M1, W1, W2, TG_SESSIONS, FRESH_LOOKBACK, FRESH_DAYS = 21, 5, 10, 63, 20, 5
_LOCK = threading.Lock()


# ---------------------------------------------------------------- sector map (SEC SIC) for the whole liquid universe
def _store_years(n=2):
    ys = sorted(f for f in os.listdir(STORE) if f.endswith(".parquet"))
    return [os.path.join(STORE, f) for f in ys[-n:]]


def liquid_now():
    """Tickers passing the liquidity gate on the store's last day."""
    df = pd.read_parquet(_store_years(1)[0], columns=["date", "ticker", "close", "volume"])
    days = sorted(df.date.unique())[-20:]
    df = df[df.date.isin(days)]
    dv = (df.close * df.volume).groupby(df.ticker).mean()
    last = df[df.date == days[-1]].set_index("ticker").close
    ok = last[(last >= MIN_PX)].index.intersection(dv[dv >= MIN_DV].index)
    return sorted(ok)


def refresh_sectors(verbose=False):
    """Pull SIC for liquid tickers without a cached submissions file; write {ticker: [sector, industry]}."""
    with _LOCK:
        os.makedirs(SF.SUBS, exist_ok=True)
        sec = SF.Sec()
        cmap = SF.ticker_map(sec)
        tick = [t for t in liquid_now() if t in cmap]
        by_cik = {}
        for t in tick:
            by_cik.setdefault(cmap[t], t)
        stale = lambda p: not os.path.exists(p) or time.time() - os.path.getmtime(p) > SF.SUBS_DAYS * 86400
        need = [c for c in by_cik if stale(os.path.join(SF.SUBS, f"{c}.json"))]
        t0 = time.time()

        def one(cik):
            s = sec.get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json") or {}
            SF._save(os.path.join(SF.SUBS, f"{cik}.json"), {"name": s.get("name"), "sic": s.get("sic"),
                     "sicDescription": s.get("sicDescription"), "fiscalYearEnd": s.get("fiscalYearEnd")})
        if need:
            with ThreadPoolExecutor(max_workers=6) as ex:
                for i, _ in enumerate(ex.map(one, need), 1):
                    if verbose and i % 250 == 0:
                        print(f"  {i}/{len(need)} SIC pulls  {time.time() - t0:.0f}s", flush=True)
        rows = {}
        old = SF._load(SECTORS_FILE, {}).get("rows", {})
        rows.update(old)                              # keep names that dropped below the gate (history stays sectored)
        for t in tick:
            s = SF._load(os.path.join(SF.SUBS, f"{cmap[t]}.json"), {})
            sec_name = SF.sector_of(s.get("sic"))
            if sec_name:
                rows[t] = [sec_name, (s.get("sicDescription") or "").title() or "Other"]
        SF._save(SECTORS_FILE, {"built": time.strftime("%Y-%m-%dT%H:%M:%S"), "rows": rows})
        msg = f"sector map: {len(rows)} tickers ({len(need)} SIC pulls, {time.time() - t0:.0f}s)"
        if verbose:
            print(msg)
        return msg


_SMAP = {"mt": None, "rows": {}}


def sector_map():
    """{ticker: (sector, industry)}: the all-stock map, plus the screener-list tickers from the fundamentals file."""
    mt = tuple(os.path.getmtime(p) if os.path.exists(p) else 0 for p in (SECTORS_FILE, SF.OUT))
    if _SMAP["mt"] != mt:
        rows = {}
        for t, r in SF._load(SF.OUT, {}).get("rows", {}).items():
            if r.get("sector"):
                rows[t] = (r["sector"], r.get("industry") or "Other")
        for t, v in SF._load(SECTORS_FILE, {}).get("rows", {}).items():
            rows[t] = tuple(v)
        _SMAP.update(mt=mt, rows=rows)
    return _SMAP["rows"]


# ---------------------------------------------------------------- the flow table
_CACHE = {}


def _sig():
    import screener_data as SD
    return (SD._store_sig(), tuple(SD._raw_sig()), tuple(sorted(os.listdir(SD.LIVE_DIR))) if os.path.isdir(SD.LIVE_DIR) else (),
            _SMAP["mt"])


def _today_sets(SD, upto, n_days):
    """{scan day: set(tickers on a Today list)} for the last n_days scan days <= upto."""
    ds = [d for d in SD.scan_dates() if d <= upto][-n_days:]
    out = {}
    years = {}
    for d in ds:
        live = os.path.join(SD.LIVE_DIR, f"{d}.json")
        if os.path.exists(live):
            r = SD._rows_for(d)
        else:
            y = int(d[:4])
            if y not in years:
                years[y] = SD._year_lists(y)
            f = years[y]
            r = f[f.date == d] if len(f) else pd.DataFrame()
        if len(r):
            rk = [c for c in r.columns if c.startswith("rank_")]
            r = r[r[rk].notna().any(axis=1)] if rk else r
            out[d] = set(r.ticker)
        else:
            out[d] = set()
    return out


def _tg_set(ts, past, d, moved):
    """The screener's Today + Grads on scan day d: on Today, or on Today in the 63 scan days before -- minus tickers you
    moved to the Backlog by hand (a move hides it until a LATER list day brings it back, as in screener_data)."""
    win = past[-TG_SESSIONS:]
    if not win:
        return set()
    today = ts[win[-1]] if win[-1] == d else set()
    last = {}
    for x in win:
        if x == d:
            continue
        for t in ts[x]:
            last[t] = x
    out = {t for t in today if moved.get(t) != d}
    for t, lx in last.items():
        if t in today:
            continue
        a = moved.get(t)
        if a is not None and a <= d and lx <= a:
            continue
        out.add(t)
    return out


def _moved():
    import screener_data as SD
    return {t: v["asof"] for t, v in SD._moved_all().items()}


def _panel(day):
    """Wide close / dollar-volume frames (dates x tickers) for the sectored universe, up to `day`."""
    smap = sector_map()
    frames = [pd.read_parquet(p, columns=["date", "ticker", "close", "volume"]) for p in _store_years(2)]
    m = pd.concat(frames)
    m = m[(m.date <= day) & m.ticker.isin(smap.keys())]
    c = m.pivot_table(index="date", columns="ticker", values="close", aggfunc="last").sort_index()
    v = m.pivot_table(index="date", columns="ticker", values="volume", aggfunc="last").reindex_like(c)
    return c, v, smap


def _returns(c, v):
    jump = c / c.shift()
    bad = ((jump > 4) | (jump < 0.25)).astype(float)   # unadjusted (reverse) splits / broken penny data
    r1m = (c / c.shift(M1) - 1).where(bad.rolling(M1, min_periods=1).max() == 0)
    r1w = (c / c.shift(W1) - 1).where(bad.rolling(W1, min_periods=1).max() == 0)
    r2w = (c / c.shift(W2) - 1).where(bad.rolling(W2, min_periods=1).max() == 0)
    dv = (c * v).rolling(20, min_periods=10).mean()
    live = (c >= MIN_PX) & (dv >= MIN_DV)
    return r1m.where(live), r1w.where(live), r2w.where(live)


def flow(day, days=60):
    """Bubbles data for the `days` sessions up to `day`: per sector and per (sector, industry) arrays aligned to `dates`."""
    import screener_data as SD
    sector_map()
    key = (day, days, _sig())
    if key in _CACHE:
        return _CACHE[key]
    c, v, smap = _panel(day)
    r1m, r1w, r2w = _returns(c, v)
    dates = [pd.Timestamp(d).strftime("%Y-%m-%d") for d in c.index[-days:]]
    r1m, r1w, r2w = r1m.iloc[-days:], r1w.iloc[-days:], r2w.iloc[-days:]
    mk1, mkw, mk2 = r1m.median(axis=1), r1w.median(axis=1), r2w.median(axis=1)
    sec_of = pd.Series({t: smap[t][0] for t in c.columns})
    ind_of = pd.Series({t: smap[t][0] + "|" + smap[t][1] for t in c.columns})

    # Today + Grads / fresh entries per day (scan days; a store day without a scan keeps the last scan day's sets)
    need = days + TG_SESSIONS + FRESH_LOOKBACK + 5
    ts = _today_sets(SD, day, need)
    sdays = sorted(ts)
    tg, fresh = {}, {}
    moved = _moved()
    for d in dates:
        past = [x for x in sdays if x <= d]
        tg[d] = _tg_set(ts, past, past[-1] if past else d, moved)
        fr = set()
        for i, x in enumerate(past[-FRESH_DAYS:]):
            j = len(past) - FRESH_DAYS + i
            prior = past[max(0, j - FRESH_LOOKBACK):j]
            fr |= ts[x] - set().union(*(ts[p] for p in prior)) if prior else set()
        fresh[d] = fr
    allmap = smap

    def pack(groups, level):
        out = {}
        for g in sorted(groups.dropna().unique()):
            cols = groups.index[groups == g]
            a1, aw, a2 = r1m[cols], r1w[cols], r2w[cols]
            n = a1.notna().sum(axis=1)
            if level == "ind" and n.iloc[-1] < MIN_IND:
                continue
            gkey = (lambda t: allmap.get(t, (None, None))[0] == g) if level == "sec" else \
                   (lambda t: "|".join(allmap.get(t, ("", ""))) == g)
            out[g] = {
                "m1": [None if pd.isna(x) else round(float(x), 4) for x in (a1.median(axis=1) - mk1)],
                "w1": [None if pd.isna(x) else round(float(x), 4) for x in (aw.median(axis=1) - mkw)],
                "m1raw": [None if pd.isna(x) else round(float(x), 4) for x in a1.median(axis=1)],
                "w1raw": [None if pd.isna(x) else round(float(x), 4) for x in aw.median(axis=1)],
                "w2": [None if pd.isna(x) else round(float(x), 4) for x in (a2.median(axis=1) - mk2)],   # y axis (2027-01-01)
                "w2raw": [None if pd.isna(x) else round(float(x), 4) for x in a2.median(axis=1)],
                "up": [None if k == 0 else round(float(u) / k, 3) for u, k in zip((aw > 0).sum(axis=1), aw.notna().sum(axis=1))],
                "n": [int(x) for x in n],
                "tg": [sum(1 for t in tg[d] if gkey(t)) for d in dates],
                "new": [sorted(t for t in fresh[d] if gkey(t)) for d in dates[-1:]][0],
                "newn": [sum(1 for t in fresh[d] if gkey(t)) for d in dates],
            }
        return out

    res = {"dates": dates, "market": {"m1": [round(float(x), 4) for x in mk1], "w1": [round(float(x), 4) for x in mkw],
                                      "w2": [round(float(x), 4) for x in mk2],
                                      "n": [int(x) for x in r1m.notna().sum(axis=1)]},
           "sectors": pack(sec_of, "sec"), "industries": pack(ind_of, "ind"),
           "params": {"min_px": MIN_PX, "min_dv": MIN_DV, "tg_sessions": TG_SESSIONS, "fresh_days": FRESH_DAYS,
                      "fresh_lookback": FRESH_LOOKBACK}}
    if len(_CACHE) > 6:
        _CACHE.clear()
    _CACHE[key] = res
    return res


def members(day, sector, industry=None):
    """Every stock in a sector (or one industry) on `day`: 1M / 1W return, on Today + Grads, fresh -- for the drill-down."""
    import screener_data as SD
    c, v, smap = _panel(day)
    r1m, r1w, _ = _returns(c, v)
    d = c.index[-1]
    ts = _today_sets(SD, day, TG_SESSIONS + FRESH_LOOKBACK + 5)
    sd = sorted(ts)
    tg = _tg_set(ts, sd, sd[-1], _moved()) if sd else set()
    fr = set()
    for i in range(max(0, len(sd) - FRESH_DAYS), len(sd)):
        fr |= ts[sd[i]] - set().union(*(ts[p] for p in sd[max(0, i - FRESH_LOOKBACK):i]))
    out = []
    for t in c.columns:
        s, ind = smap[t]
        if s != sector or (industry and ind != industry) or pd.isna(r1m.at[d, t]):
            continue
        out.append({"t": t, "ind": ind, "m1": round(float(r1m.at[d, t]), 4),
                    "w1": None if pd.isna(r1w.at[d, t]) else round(float(r1w.at[d, t]), 4),
                    "close": round(float(c.at[d, t]), 2), "tg": t in tg, "new": t in fr})
    out.sort(key=lambda r: -r["m1"])
    return {"date": pd.Timestamp(d).strftime("%Y-%m-%d"), "sector": sector, "industry": industry, "rows": out}


if __name__ == "__main__":
    if "--no-pull" not in sys.argv:
        print(refresh_sectors(verbose=True))
    import screener_data as SD
    f = flow(SD.scan_dates()[-1], 10)
    print("day", f["dates"][-1], "market 1M median", f["market"]["m1"][-1], "stocks", f["market"]["n"][-1])
    print("on Today + Grads, summed:", sum(r["tg"][-1] for r in f["sectors"].values()))
    for s, r in sorted(f["sectors"].items(), key=lambda kv: -(kv[1]["m1"][-1] if kv[1]["m1"][-1] is not None else -9)):
        print(f"  {s:24s} n={r['n'][-1]:5d}  1M vs mkt {r['m1'][-1] * 100:+6.1f}%  1W vs mkt {r['w1'][-1] * 100:+6.1f}%  "
              f"up {r['up'][-1] * 100:3.0f}%  on list {r['tg'][-1]:3d}  new5d {r['newn'][-1]}")
