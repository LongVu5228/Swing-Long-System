"""
Data layer for the local HTF screener (screener.html / chart.html, served by server.py).

Lists: the exact backtest scan (scan_htf_universe_v2.filter_all_cached_years_bucketed): ADR14 >= 5%, ADV30 >= $10M,
MktCap >= $50M, SMA10 and SMA20 rising over their own periods, then the top 16 per market-cap bucket
(small 50M-2B / mid 2-10B / large 10B+) by 1M / 3M / 6M return. Replay mode rebuilds any past date from the cached
P123 pull (raw_data_htf_v2/<year>.parquet). Live mode (later): the VPS job drops live_scanner/lists/<date>.json in
the same shape and it takes precedence over the raw rebuild for that date.

Graduates: tickers on any list in the GRAD_SESSIONS sessions before the date but not on today's lists.

Bars: list_daily/ (still-listed rows) or delisted_daily/ (^ rows) from the backtest caches; tickers missing there,
or stale for the date asked, are pulled from Massive on demand into backtest_data/screener_daily/. Everything sent
to the browser is cut at the as-of date, so a replay date never shows the future.

Armed flags: armed_replay.json / armed_live.json next to this file (replay practice never mixes with live).
Window = the 15 sessions after the arm date (the arm day is the confirmation day, orders from the next session).
No trade simulation (removed 2026-11-30): the screener only reports price facts. "Crossed R1" = the first session
after the arm date whose high >= R1 + 1c, tagged with the SPY gate for that day (SPY's PRIOR close vs its 200-day
SMA; below = entries OFF, so no trade would be taken). Real positions come from DAS once it is wired in.
"""

import json
import math
import os
import re
import sys
import threading
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
ADV = os.path.dirname(HERE)
HTF = os.path.dirname(ADV)
if HTF not in sys.path:
    sys.path.insert(0, HTF)
import htf_backtest.config  # noqa: E402,F401  (puts ep_backtest on the path)
from ep_backtest import calendar_utils  # noqa: E402

DATA = os.path.join(HTF, "backtest_data")
RAW = os.path.join(HTF, "raw_data_htf_v2")
LIST_CACHE = os.path.join(DATA, "screener_lists")
SCR_DAILY = os.path.join(DATA, "screener_daily")
LIVE_DIR = os.path.join(HTF, "live_scanner", "lists")
MASTER = os.path.join(ADV, "htf_annotations_master.csv")
LOCAL_STORE = os.path.join(HERE, "annotations_local.json")
SETTINGS = os.path.join(HERE, "screener_settings.json")
ARMED = {"replay": os.path.join(HERE, "armed_replay.json"), "live": os.path.join(HERE, "armed_live.json")}

ADR_MIN, ADV_MIN, CAP_MIN, TOP_N = 5.0, 10_000_000, 50, 16
BUCKETS = [("small", 50, 2_000), ("mid", 2_000, 10_000), ("large", 10_000, float("inf"))]
WINDOWS = ["1m", "3m", "6m"]
GRAD_SESSIONS = 63                   # ~3 months (older -> backlog)
WINDOW_SESSIONS = 15
STOP_ADR = 0.75
PATTERNS = ["Green HTF", "Perfect HTF", "Big Green Flag", "Big Perfect Flag", "Red HTF", "Big Red Flag"]
RED = {"Red HTF", "Big Red Flag"}
LOCK = threading.Lock()
TD = calendar_utils.TRADING_DAYS


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def d10(x):
    return str(x)[:10]


# ------------------------------------------------------------------ lists
_YEAR = {}


def _raw_sig():
    """Changes whenever p123_daily.py appends days -> every in-memory cache below is rebuilt."""
    return tuple((f, os.path.getmtime(os.path.join(RAW, f))) for f in sorted(os.listdir(RAW)) if f.endswith(".parquet"))


_SIG = [None]


def _fresh():
    sig = _raw_sig()
    if sig != _SIG[0]:
        global _DATES, _ALL
        _YEAR.clear(); _DATES = None; _ALL = None; _SIG[0] = sig


def _year_lists(y):
    """Gated + ranked rows (any rank <= TOP_N) for one year, cached to parquet (rebuilt if the raw file changes)."""
    _fresh()
    if y in _YEAR:
        return _YEAR[y]
    src = os.path.join(RAW, f"{y}.parquet")
    if not os.path.exists(src):
        _YEAR[y] = pd.DataFrame()
        return _YEAR[y]
    os.makedirs(LIST_CACHE, exist_ok=True)
    dst = os.path.join(LIST_CACHE, f"{y}.parquet")
    if os.path.exists(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
        _YEAR[y] = pd.read_parquet(dst)
        return _YEAR[y]
    r = pd.read_parquet(src).dropna(subset=["adr14", "adv30", "mktcap", "sma10_rising_diff", "sma20_rising_diff"])
    r = r[(r.adr14 >= ADR_MIN) & (r.adv30 >= ADV_MIN) & (r.mktcap >= CAP_MIN)
          & (r.sma10_rising_diff > 0) & (r.sma20_rising_diff > 0)].copy()
    r["bucket"] = None
    for name, lo, hi in BUCKETS:
        r.loc[(r.mktcap >= lo) & (r.mktcap < hi), "bucket"] = name
    keep = np.zeros(len(r), bool)
    for w in WINDOWS:
        col = f"ret_{w}"
        rk = r.groupby(["date", "bucket"])[col].rank(method="first", ascending=False)
        r[f"rank_{w}"] = rk.where((rk <= TOP_N) & r[col].notna())
        keep |= r[f"rank_{w}"].notna().to_numpy()
    r = r[keep].reset_index(drop=True)
    r["date"] = r.date.astype(str).str[:10]
    r.to_parquet(dst, index=False)
    _YEAR[y] = r
    return r


def _live_dates():
    if not os.path.isdir(LIVE_DIR):
        return []
    return sorted(f[:10] for f in os.listdir(LIVE_DIR) if re.match(r"\d{4}-\d{2}-\d{2}\.json$", f))


_DATES = None


def scan_dates():
    """All dates the screener can show: every raw P123 date plus live drops."""
    global _DATES
    _fresh()
    if _DATES is None:
        # each raw file's dates are remembered on disk until that file changes (reading all 22 took ~5 s every start)
        memo, known, ds = os.path.join(LIST_CACHE, "_scan_dates.json"), {}, set()
        try:
            with open(memo, encoding="utf-8") as fh:
                known = json.load(fh)
        except (OSError, ValueError):
            pass
        now = {}
        for f, mt in _raw_sig():
            old = known.get(f)
            now[f] = old if old and old["mtime"] == mt else {"mtime": mt, "dates": sorted(
                set(pd.read_parquet(os.path.join(RAW, f), columns=["date"]).date.astype(str).str[:10].unique()))}
            ds |= set(now[f]["dates"])
        if now != known:
            try:
                os.makedirs(LIST_CACHE, exist_ok=True)
                tmp = f"{memo}.{os.getpid()}.{threading.get_ident()}.tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(now, fh)
                os.replace(tmp, memo)
            except OSError:                              # only a speed-up: never fail the page over it
                pass
        _DATES = sorted(ds)
    return sorted(set(_DATES) | set(_live_dates()))


def _rows_for(day):
    live = os.path.join(LIVE_DIR, f"{day}.json")
    if os.path.exists(live):
        with open(live, encoding="utf-8") as fh:
            return pd.DataFrame(json.load(fh)["rows"])
    y = _year_lists(int(day[:4]))
    return y[y.date == day] if len(y) else pd.DataFrame()


_LCACHE = {}


def lists_for(day):
    """Cached per day; rebuilt when P123 days are added or a ticker is moved to the backlog."""
    mv = os.path.getmtime(MOVED) if os.path.exists(MOVED) else 0
    key = (day, _raw_sig(), mv)
    if key not in _LCACHE:
        if len(_LCACHE) > 40:
            _LCACHE.clear()
        _LCACHE[key] = _lists_for(day)
    return dict(_LCACHE[key])


def _lists_for(day):
    """{"1m_small": [row...], ...} sorted by rank, plus graduates and badges (which lists each ticker is on)."""
    today = _rows_for(day)
    out, on = {}, {}
    for w in WINDOWS:
        for b, _, _ in BUCKETS:
            key = f"{w}_{b}"
            if today.empty:
                out[key] = []
                continue
            g = today[(today.bucket == b) & today[f"rank_{w}"].notna()].sort_values(f"rank_{w}")
            out[key] = [dict(ticker=r.ticker, rank=int(r[f"rank_{w}"]), ret=float(r[f"ret_{w}"]), mktcap=float(r.mktcap),
                             adr=float(r.adr14), adv=float(r.adv30), bucket=b) for _, r in g.iterrows()]
            for r in out[key]:
                on.setdefault(r["ticker"], []).append(w.upper())
    # Today tickers you sent to the backlog on THIS screener day are hidden from Today (2026-12-01). On a later day a
    # scan hit brings them straight back (the move only covers list days up to the day you moved it).
    mv_today = {t for t, v in _moved_all().items() if v["asof"] == day and t in on}
    if mv_today:
        out = {k: [r for r in v if r["ticker"] not in mv_today] for k, v in out.items()}
    # graduates: on a list in the prior GRAD_SESSIONS sessions (~3 months), on no list today
    pos = TD.searchsorted(pd.Timestamp(day))
    first = d10(TD[max(0, pos - GRAD_SESSIONS)].date())
    hist = []
    for y in range(int(first[:4]), int(day[:4]) + 1):
        f = _year_lists(y)
        if len(f):
            hist.append(f[(f.date >= first) & (f.date < day)])
    h = pd.concat(hist) if hist else pd.DataFrame()
    if len(h):
        h = h[~h.ticker.isin(on)]
    moved = _moved_to_backlog(day, h)
    if len(h) and moved:
        h = h[~h.ticker.isin(moved)]
    grads, gbadges = _past_lists(h)
    return {"date": day, "lists": out, "moved": sorted(moved), "badges": {t: sorted(set(v)) for t, v in on.items()},
            "graduates": grads, "gbadges": gbadges, "grad_from": first,
            "live": is_live(day)}


def is_live(day):
    """The newest scan day, if it is recent (P123 feed current) -> LIVE mode with its own armed list."""
    ds = scan_dates()
    recent = (pd.Timestamp.now().normalize() - pd.Timestamp(day)).days <= 6
    return os.path.exists(os.path.join(LIVE_DIR, f"{day}.json")) or (day == ds[-1] and recent)


def _past_lists(h):
    """Rows of past list appearances -> per list (window x cap bucket) one entry per ticker: last day on THAT list,
    days on it, best rank, and its numbers on that last day; newest first. Plus badges: which lists it was on."""
    out = {f"{w}_{b}": [] for w in WINDOWS for b, _, _ in BUCKETS}
    badges = {}
    if h is None or not len(h):
        return out, badges
    h = h.sort_values("date")
    for w in WINDOWS:
        hw = h[h[f"rank_{w}"].notna()]
        if not len(hw):
            continue
        g = hw.groupby(["bucket", "ticker"], sort=False)
        agg = g.agg(last_seen=("date", "max"), days_on=("date", "nunique"), best_rank=(f"rank_{w}", "min"),
                    mktcap=("mktcap", "last"), adr=("adr14", "last"), ret=(f"ret_{w}", "last")).reset_index()
        for b, gb in agg.groupby("bucket"):
            gb = gb.sort_values(["last_seen", "best_rank"], ascending=[False, True])
            out[f"{w}_{b}"] = [dict(ticker=r.ticker, last_seen=r.last_seen, days_on=int(r.days_on), best_rank=int(r.best_rank),
                                    bucket=b, mktcap=float(r.mktcap), adr=float(r.adr),
                                    ret=None if pd.isna(r.ret) else float(r.ret)) for r in gb.itertuples()]
        for t in agg.ticker.unique():
            badges.setdefault(t, set()).add(w.upper())
    return out, {t: sorted(v) for t, v in badges.items()}


_ALL = None


def _all_lists():
    """Every list appearance 2005 -> now (built once per server run from the per-year caches)."""
    global _ALL
    _fresh()
    if _ALL is None:
        ys = sorted(int(f[:4]) for f in os.listdir(RAW) if f[:4].isdigit() and f.endswith(".parquet"))
        _ALL = pd.concat([_year_lists(y) for y in ys if len(_year_lists(y))], ignore_index=True)
    return _ALL


def _gone(ticker, day):
    """Delisted before this date? List rows of delisted names end in ^YY (the delisting year)."""
    m = re.search(r"\^(\d{2})$", ticker)
    if not m:
        return False
    y = 2000 + int(m.group(1))
    if y != int(day[:4]):
        return y < int(day[:4])
    return (_last_bar(ticker) or "9999") < day        # delisted this year: gone once its last bar is behind us


_LAST = {}


def _last_bar(ticker):
    if ticker not in _LAST:
        p = os.path.join(DATA, "delisted_daily", safe(ticker) + ".parquet")
        _LAST[ticker] = None
        if os.path.exists(p):
            d = pd.read_parquet(p, columns=["date"]).date
            if len(d):
                _LAST[ticker] = str(pd.to_datetime(d).max())[:10]
        else:                                          # no delisted-bar file: last bar of the base symbol in the store
            try:
                from htf_backtest import market_store as MS
                st = MS.read_ticker(re.split(r"[.^]", ticker)[0])
                if len(st):
                    _LAST[ticker] = st.date.iloc[-1]
            except Exception:  # noqa: BLE001
                pass
    return _LAST[ticker]


def backlog_for(day):
    """Backlog: tickers whose LAST appearance on any list was before the graduate window (> ~3 months ago), back to
    the start of the data, minus names already delisted by this date. Once a ticker hits a scan it never leaves the
    screener: today -> graduates -> backlog."""
    L = lists_for(day)
    first, moved = L["grad_from"], set(L["moved"])
    recent = set(L["badges"]) | set(L["gbadges"])
    a = _all_lists()
    h = a[a.date < first]
    h = h[~h.ticker.isin(recent)]
    if moved:                                   # graduates you sent to the backlog: all their past appearances
        h = pd.concat([h[~h.ticker.isin(moved)], a[(a.date <= day) & a.ticker.isin(moved)]])   # <= day: moved off Today
    h = h[~h.ticker.map(lambda t: _gone(t, day))]
    lists, badges = _past_lists(h)
    return {"date": day, "backlog": lists, "bbadges": badges, "before": first, "moved": sorted(moved)}


# ---- "move to backlog": graduates you don't expect to set up soon. Stored with the screener date you moved it on;
# it applies from that date on and lapses by itself once the ticker is back on a list after that date (it shows in
# Today, then in Graduates again when it drops off).
MOVED = os.path.join(HERE, "moved_to_backlog.json")


def _moved_all():
    if not os.path.exists(MOVED):
        return {}
    with open(MOVED, encoding="utf-8") as fh:
        return json.load(fh)


def _moved_to_backlog(day, hist):
    m = {t: v["asof"] for t, v in _moved_all().items() if v["asof"] <= day}
    if not m or hist is None or not len(hist):
        return set(m) if m else set()
    last = hist.groupby("ticker").date.max()
    return {t for t, asof in m.items() if t not in last.index or last[t] <= asof}


def move_to_backlog(ticker, asof, undo=False):
    with LOCK:
        d = _moved_all()
        if undo:
            d.pop(ticker, None)
        else:
            d[ticker] = {"asof": asof, "at": datetime.now().isoformat(timespec="seconds")}
        with open(MOVED + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=1)
        os.replace(MOVED + ".tmp", MOVED)
    if not undo:                                    # sending it to the Backlog ends the "Watch" mark
        cur = tags_get()["tickers"].get(ticker, [])
        if WATCH_TAG in cur:
            tags_set(ticker, [t for t in cur if t != WATCH_TAG])
    return {"ok": True}


# ------------------------------------------------------------------ bars
_FETCHED = set()          # tickers already refreshed from Massive this server run


def _massive(sym, start, end):
    from htf_backtest.delisted_bars import fetch_daily
    return fetch_daily(sym, start, end)


def _read(p):
    df = pd.read_parquet(p)
    if df.empty or not {"open", "high", "low", "close", "date"} <= set(df.columns):
        return None
    df = df.dropna(subset=["open", "high", "low", "close"]).copy()
    df["date"] = pd.to_datetime(df.date).dt.strftime("%Y-%m-%d")
    if "volume" not in df:
        df["volume"] = 0
    df["volume"] = df.volume.fillna(0)
    return df.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)


def _from_store(ticker, asof, st=None):
    """Bars from the all-stock store (htf_backtest.market_store), with pre-store history prepended from the old
    per-ticker caches. None if the store doesn't cover asof for this ticker (then the old path runs).
    st: this ticker's store bars if already read (preload)."""
    try:
        from htf_backtest import market_store as MS
        cov = MS.coverage()
    except Exception:  # noqa: BLE001
        return None
    if not cov or asof < cov[0]:
        return None
    if st is None:
        st = MS.read_ticker(ticker, asof)
    if st.empty or st.date.iloc[-1] < min(asof, cov[1]):
        return None                                   # not traded through asof in the store: let the old path try
    st = st.drop(columns=["ticker"])
    for p in (os.path.join(SCR_DAILY, safe(ticker) + ".parquet"), os.path.join(DATA, "list_daily", safe(ticker) + ".parquet")):
        if os.path.exists(p):
            old = _read(p)
            if old is not None:
                st = pd.concat([old[old.date < st.date.iloc[0]][["date", "open", "high", "low", "close", "volume"]], st])
                break
    return st.reset_index(drop=True)


_BCACHE = {}


def _store_sig():
    """Changes when the all-stock store gets new days -> cached bars are re-read."""
    p = os.path.join(DATA, "market_daily", "_state.json")
    return os.path.getmtime(p) if os.path.exists(p) else 0


_PRELOAD = threading.Lock()


def preload(tickers, asof):
    """Read many tickers' bars in one pass into bars_for's cache. Only a speed-up: whatever it can't serve (names the
    store doesn't cover, or any error) is simply left for bars_for to load the usual way. Returns how many were added."""
    try:
        from htf_backtest import market_store as MS
        with _PRELOAD:
            sig = _store_sig()
            miss = [t for t in dict.fromkeys(tickers) if "^" not in t and (t, asof, sig) not in _BCACHE]
            if len(miss) < 2:
                return 0
            n = 0
            for t, st in MS.read_many(miss, asof).items():
                s = _from_store(t, asof, st)
                if s is not None:
                    _BCACHE[(t, asof, sig)] = s
                    n += 1
            return n
    except Exception as exc:  # noqa: BLE001
        print("preload skipped:", exc)
        return 0


def preload_day(day):
    """Everything the screener shows for a day: Today + Graduates, the live armed list, SPY."""
    L = lists_for(day)
    return preload(["SPY", *(i["ticker"] for i in _load("live")), *L["badges"], *L["gbadges"]], day)


def bars_for(ticker, asof):
    """Cached wrapper (2026-11-26: re-reading the store for every armed ticker on every refresh took ~0.3 s each)."""
    key = (ticker, asof, _store_sig())
    df = _BCACHE.get(key, _BCACHE)                        # _BCACHE itself = "not cached" (None is a valid value)
    if df is _BCACHE:
        if len(_BCACHE) > 1200:
            _BCACHE.clear()
        df = _BCACHE[key] = _bars_for(ticker, asof)
    return df


def _bars_for(ticker, asof):
    """Daily bars through asof (cut there). All-stock store first; else the per-ticker caches, topped up from
    Massive one ticker at a time (slow on the free tier -- the store exists to avoid this)."""
    if "^" in ticker:
        p = os.path.join(DATA, "delisted_daily", safe(ticker) + ".parquet")
        return _read(p) if os.path.exists(p) else None
    s = _from_store(ticker, asof)
    if s is not None:
        return s
    srcs = [os.path.join(SCR_DAILY, safe(ticker) + ".parquet"), os.path.join(DATA, "list_daily", safe(ticker) + ".parquet")]
    df = None
    for p in srcs:
        if os.path.exists(p):
            df = _read(p)
            if df is not None and df.date.iloc[-1] >= asof:
                break
    stale = df is None or df.date.iloc[-1] < asof
    if stale and ticker not in _FETCHED and asof >= "2015-01-01":
        _FETCHED.add(ticker)
        today = date.today().isoformat()
        start = d10(pd.Timestamp(asof) - pd.Timedelta(days=6 * 366)) if df is None else df.date.iloc[0]
        try:
            new = _massive(ticker, start, today)
        except Exception:  # noqa: BLE001
            new = pd.DataFrame()
        if len(new):
            new["date"] = pd.to_datetime(new.date).dt.strftime("%Y-%m-%d")
            df = pd.concat([df, new]) if df is not None else new
            df = df.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
            os.makedirs(SCR_DAILY, exist_ok=True)
            df.to_parquet(srcs[0], index=False)
    if df is None:
        return None
    return df[df.date <= asof].reset_index(drop=True)


def adr14(df):
    """Backtest ADR14 for an entry the session after the last bar: (mean high - mean low, last 14) / last close."""
    if df is None or len(df) < 15:
        return None
    w = df.tail(14)
    return float((w.high.mean() - w.low.mean()) / df.close.iloc[-1])


def spy_status(asof):
    s = bars_for("SPY", asof)
    if s is None or len(s) < 200:
        p = os.path.join(DATA, "index_SPY.parquet")
        s = _read(p)
        s = s[s.date <= asof] if s is not None else None
    if s is None or len(s) < 200:
        return None
    sma = float(s.close.tail(200).mean())
    c = float(s.close.iloc[-1])
    return {"date": s.date.iloc[-1], "close": c, "sma200": sma, "above": c > sma, "pct": c / sma - 1}


# ------------------------------------------------------------------ earnings + past flags
_EARN = None


AV_FILE = os.path.join(DATA, "earnings_alphavantage.csv")
_AV = {"day": None, "by": {}}


def _av_calendar():
    """Upcoming reports for every US stock, next 3 months, from Alpha Vantage's EARNINGS_CALENDAR (2026-12-24).
    One request per day at most (free key: 25 a day), saved to AV_FILE; if a download fails (no key, limit, network)
    the last saved copy is used. Key: ALPHAVANTAGE_API_KEY in the repo-root .env, never printed or logged."""
    today = date.today().isoformat()
    if _AV["day"] == today:
        return _AV["by"]
    _AV["day"] = today
    fresh = os.path.exists(AV_FILE) and datetime.fromtimestamp(os.path.getmtime(AV_FILE)).date().isoformat() == today
    if not fresh:
        try:
            import requests
            from dotenv import dotenv_values
            key = dotenv_values(os.path.join(os.path.dirname(HTF), "..", ".env")).get("ALPHAVANTAGE_API_KEY") \
                or os.environ.get("ALPHAVANTAGE_API_KEY")
            if key:
                r = requests.get("https://www.alphavantage.co/query", timeout=60,
                                 params={"function": "EARNINGS_CALENDAR", "horizon": "3month", "apikey": key})
                txt = r.text
                if r.status_code == 200 and txt.startswith("symbol,") and txt.count("\n") > 100:
                    tmp = AV_FILE + ".tmp"
                    with open(tmp, "w", encoding="utf-8", newline="") as fh:
                        fh.write(txt)
                    os.replace(tmp, AV_FILE)
                else:
                    print(f"[earnings] Alpha Vantage gave no calendar today (HTTP {r.status_code}): keeping the last copy", flush=True)
        except Exception as exc:  # noqa: BLE001 -- the screener must still load without it
            print(f"[earnings] Alpha Vantage download failed ({type(exc).__name__}): keeping the last copy", flush=True)
    by = {}
    if os.path.exists(AV_FILE):
        try:
            c = pd.read_csv(AV_FILE, usecols=["symbol", "reportDate"], dtype=str)
            for t, d in zip(c.symbol.tolist(), c.reportDate.tolist()):
                if isinstance(t, str) and isinstance(d, str):
                    by.setdefault(t.replace("-", "."), set()).add(d[:10])
        except Exception:  # noqa: BLE001
            pass
    _AV["by"] = by
    return by


def earnings(sym):
    """Report dates for a ticker: the Benzinga history file (past, up to its last pull) + Alpha Vantage's upcoming dates."""
    global _EARN
    if _EARN is None:
        e = pd.read_parquet(os.path.join(DATA, "earnings_benzinga.parquet"), columns=["ticker", "date"])
        e["date"] = pd.to_datetime(e.date).dt.strftime("%Y-%m-%d")
        by = {}
        for t, d in zip(e.ticker.tolist(), e.date.tolist()):
            if isinstance(t, str) and isinstance(d, str):
                by.setdefault(t, set()).add(d)
        _EARN = {t: sorted(v) for t, v in by.items()}
    base = re.split(r"[.^]", sym)[0]
    av = _av_calendar().get(sym) or _av_calendar().get(base)
    have = _EARN.get(base, [])
    if not av:
        return have
    today = date.today().isoformat()                  # an upcoming date from Alpha Vantage beats an old projected one
    return sorted({d for d in have if d <= today} | av)


def _ymd(x):
    try:
        s = str(int(float(x)))
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    except (TypeError, ValueError):
        return None


_MASTER = None
_HAND = None


def _hand_labels():
    """(ticker, flag_no) -> your pattern call: hand truth file first, else the recorded pattern (backtest labels())."""
    global _HAND
    if _HAND is None:
        try:
            from htf_backtest.entry_test_report import labels
            lab = labels()
            _HAND = {(t, int(f)): h for t, f, h in zip(lab.ticker, lab.flag_no, lab.hand)}
        except Exception:  # noqa: BLE001
            _HAND = {}
    return _HAND


def past_flags(ticker, asof, df):
    """Flags recorded on this ticker before asof: TradingView master + local recorder store. R1 = the r1 bar's high."""
    global _MASTER
    if _MASTER is None:
        _MASTER = pd.read_csv(MASTER, usecols=["ticker", "flag_no", "flag_start", "setup_confirmed", "final_flag_end",
                                              "r1_source_bar", "r1_price", "pattern_recorded"]) if os.path.exists(MASTER) else pd.DataFrame()
    out = []
    hand = _hand_labels()
    if len(_MASTER):
        for r in _MASTER[(_MASTER.ticker == ticker) & (_MASTER.flag_no > 0)].itertuples():
            conf = _ymd(r.setup_confirmed)
            if conf and conf <= asof:
                pat = hand.get((ticker, int(r.flag_no)))
                if not isinstance(pat, str):
                    pat = r.pattern_recorded if isinstance(r.pattern_recorded, str) else None
                out.append(dict(start=_ymd(r.flag_start), conf=conf, end=min(_ymd(r.final_flag_end) or conf, asof),
                                r1_date=_ymd(r.r1_source_bar), r1=None if pd.isna(r.r1_price) else float(r.r1_price),
                                pattern=pat, src="TV"))
    if not out and os.path.exists(LOCAL_STORE):
        with open(LOCAL_STORE, encoding="utf-8") as fh:
            st = json.load(fh).get(ticker, {})
        hi = dict(zip(df.date, df.high)) if df is not None else {}
        for f in st.get("flags", []):
            if f.get("conf") and f["conf"] <= asof:
                out.append(dict(start=f.get("start"), conf=f["conf"], end=min(f.get("end") or f["conf"], asof),
                                r1_date=f.get("r1"), r1=hi.get(f.get("r1")), pattern=f.get("pattern"), src="local"))
    return out


# ------------------------------------------------------------------ armed store
def _load(mode):
    p = ARMED[mode]
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as fh:
        return json.load(fh)


def _save(mode, items):
    p = ARMED[mode]
    with open(p + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(items, fh, indent=1)
    os.replace(p + ".tmp", p)


DRAWINGS = os.path.join(HERE, "drawings.json")


def drawings_get(tickers):
    if not os.path.exists(DRAWINGS):
        return {t: [] for t in tickers}
    with open(DRAWINGS, encoding="utf-8") as fh:
        d = json.load(fh)
    return {t: d.get(t, []) for t in tickers}


def drawings_set(ticker, items):
    """Replace one ticker's drawings (validated: trendlines and horizontal lines only). Each keeps "at" = when it
    was drawn or last edited (the browser stamps it; a missing stamp gets now) -> the "Recently drawn" tab."""
    def date_ok(x):
        return isinstance(x, str) and re.match(r"^\d{4}-\d{2}-\d{2}$", x)
    now = datetime.now().isoformat(timespec="seconds")
    clean_items = []
    for it in (items or [])[:500]:
        at = it.get("at") if isinstance(it.get("at"), str) and re.match(r"^\d{4}-\d{2}-\d{2}T", it.get("at", "")) else now
        if it.get("type") == "hline" and isinstance(it.get("price"), (int, float)):
            clean_items.append({"type": "hline", "price": float(it["price"]), "at": at[:19]})
        elif it.get("type") == "trend":
            a, b = it.get("a"), it.get("b")
            if all(isinstance(p, list) and len(p) == 2 and date_ok(p[0]) and isinstance(p[1], (int, float)) for p in (a, b)):
                clean_items.append({"type": "trend", "a": [a[0], float(a[1])], "b": [b[0], float(b[1])], "at": at[:19]})
    with LOCK:
        d = {}
        if os.path.exists(DRAWINGS):
            with open(DRAWINGS, encoding="utf-8") as fh:
                d = json.load(fh)
        if clean_items:
            d[ticker] = clean_items
        else:
            d.pop(ticker, None)
        with open(DRAWINGS + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=1)
        os.replace(DRAWINGS + ".tmp", DRAWINGS)
    return clean_items


# ---- tags: your own labels per ticker (UT uptrending, DT downtrending, plus any you add)
TAGS = os.path.join(HERE, "tags.json")
DEFAULT_TAGS = ["UT", "DT", "N/A"]
WATCH_TAG = "Watch"     # 2026-12-08: blue "on watch" mark (click the ticker name on a grid card); listed first in every sort
PATTERN_TAG = {"Green HTF": "SG", "Big Green Flag": "BG", "Perfect HTF": "PF", "Big Perfect Flag": "BPF"}
# arming a flag adds its pattern as a tag; red patterns (watch only, not traded) add none


def tags_get():
    d = {"vocab": list(DEFAULT_TAGS), "tickers": {}}
    if os.path.exists(TAGS):
        with open(TAGS, encoding="utf-8") as fh:
            d.update(json.load(fh))
    return d


def tag_touched_ut(ticker):
    """A flag that touched R1 gets UT (any DT removed); its pattern tag and the rest stay."""
    cur = tags_get()["tickers"].get(ticker, [])
    if "UT" not in cur:
        tags_set(ticker, [t for t in cur if t != "DT"] + ["UT"])


def tags_set(ticker=None, tags=None, vocab=None):
    """Set one ticker's tags (and/or the tag vocabulary). Tags are short words: letters, digits, - and _ (max 12)."""
    ok = lambda t: isinstance(t, str) and re.match(r"^[A-Za-z0-9_/\-]{1,12}$", t)     # "/" allowed: N/A
    with LOCK:
        d = tags_get()
        if vocab is not None:
            d["vocab"] = [t for t in dict.fromkeys(vocab) if ok(t)][:30]
        if ticker:
            clean_t = [t for t in dict.fromkeys(tags or []) if ok(t)][:10]
            if "DT" in clean_t:                     # 2026-12-08: a DT tag ends the "Watch" mark
                clean_t = [t for t in clean_t if t != WATCH_TAG]
            for t in clean_t:                       # a new tag typed on a ticker joins the vocabulary
                if t not in d["vocab"]:
                    d["vocab"].append(t)
            if clean_t:
                d["tickers"][ticker] = clean_t
            else:
                d["tickers"].pop(ticker, None)
        with open(TAGS + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=1)
        os.replace(TAGS + ".tmp", TAGS)
    return d


def drawings_recent(days=30):
    """Tickers whose latest drawing (made or edited) is within `days` of now, newest first."""
    if not os.path.exists(DRAWINGS):
        return []
    with open(DRAWINGS, encoding="utf-8") as fh:
        d = json.load(fh)
    mtime = datetime.fromtimestamp(os.path.getmtime(DRAWINGS)).isoformat(timespec="seconds")
    cut = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    out = []
    for t, items in d.items():
        if not items:
            continue
        last = max(it.get("at") or mtime for it in items)      # drawings from before the stamp existed: file time
        if last >= cut:
            out.append({"ticker": t, "last_drawn": last, "n": len(items)})
    return sorted(out, key=lambda x: x["last_drawn"], reverse=True)


def settings(new=None):
    s = {"account": 35000.0, "risk_pct": 0.1}      # 0.1%: user downsized 2026-12-24
    if os.path.exists(SETTINGS):
        with open(SETTINGS, encoding="utf-8") as fh:
            s.update(json.load(fh))
    if new:
        for k in ("account", "risk_pct"):
            if k in new:
                s[k] = float(new[k])
        with open(SETTINGS, "w", encoding="utf-8") as fh:
            json.dump(s, fh, indent=1)
    return s


def arm(mode, body):
    """Create or update an armed / watch item. Red patterns can only be saved as watch."""
    pat = body.get("pattern")
    if pat not in PATTERNS:
        raise ValueError("pick a flag type")
    status = "watch" if pat in RED else body.get("status", "armed")
    with LOCK:
        items = _load(mode)
        it = next((x for x in items if x["id"] == body.get("id")), None) if body.get("id") else None
        if it is None:
            # one live flag per ticker (2026-12-01: VOR got armed twice): arming a ticker that is already armed /
            # watched updates that flag instead of adding a second one. A new R1 restarts it from this day.
            it = next((x for x in items if x["ticker"] == body["ticker"] and x.get("status") in ("armed", "watch")), None)
            if it is not None and (round(float(body["r1"]), 4) != it.get("r1") or body["r1_date"] != it.get("r1_date")):
                it["armed_on"] = body["asof"]
        if it is None:
            it = {"id": f"{body['ticker']}-{body['asof']}-{datetime.now():%H%M%S}", "ticker": body["ticker"],
                  "armed_on": body["asof"], "created": datetime.now().isoformat(timespec="seconds")}
            items.append(it)
        it.update(r1=round(float(body["r1"]), 4), r1_date=body["r1_date"], pattern=pat, status=status,
                  updated=datetime.now().isoformat(timespec="seconds"))
        _save(mode, items)
    # the pattern also becomes a tag (re-arming with another pattern swaps it; other tags stay)
    # 2026-12-03: arming also drops the UT / DT trend tags (they're for picking candidates; an armed flag is past that).
    # Watch-only (red) flags keep them.
    cur = tags_get()["tickers"].get(it["ticker"], [])
    drop = set(PATTERN_TAG.values()) | {WATCH_TAG} | (set() if status == "watch" else {"UT", "DT"})   # arming ends "Watch"
    tags_set(it["ticker"], [t for t in cur if t not in drop] + ([PATTERN_TAG[pat]] if pat in PATTERN_TAG else []))
    return it


def disarm(mode, item_id):
    with LOCK:
        items = _load(mode)
        for x in items:
            if x["id"] == item_id:
                x["was"] = x.get("status")            # a removed watch item is not shown in History
                x["status"] = "disarmed"
                x["updated"] = datetime.now().isoformat(timespec="seconds")
        _save(mode, items)


def _soon(asof, n=10):
    """The session n trading days after asof (earnings this close get flagged)."""
    return d10(calendar_utils.sessions_from(pd.Timestamp(asof).date() + timedelta(days=1), n)[-1])


def _window_end(armed_on):
    return d10(calendar_utils.sessions_from(pd.Timestamp(armed_on).date() + timedelta(days=1), WINDOW_SESSIONS)[-1])


def _sessions_between(a, b):
    """Sessions strictly after a, up to and including b."""
    return int(((TD > pd.Timestamp(a)) & (TD <= pd.Timestamp(b))).sum())


def _crossed_on(df, it, asof):
    """First session after the arm date whose high reached R1 + 1c (None = not yet). A price fact, not a trade."""
    trig = round(float(it.get("r1_orig") or it["r1"]) + 0.01, 2)     # the R1 you drew (R1 may be raised since)
    after = df[(df.date > it["armed_on"]) & (df.date <= asof)]
    hit = after[after.high >= trig]
    return hit.date.iloc[0] if len(hit) else None


_SPYGATE = {}


def spy_gate(day):
    """The entry rule's SPY filter for a session: SPY's PRIOR close vs its 200-day SMA (True = entries allowed)."""
    if day in _SPYGATE:
        return _SPYGATE[day]
    last = scan_dates()[-1]                               # one SPY read for every day asked, cut to the day (2026-12-11)
    s = bars_for("SPY", max(day, last)) if day >= "2018-01-02" else bars_for("SPY", day)
    if s is not None:
        s = s[s.date <= day].reset_index(drop=True)
    if s is None or len(s) < 201:
        p = os.path.join(DATA, "index_SPY.parquet")
        s = _read(p)
        s = s[s.date <= day] if s is not None else None
    if s is None:
        return None
    s = s[s.date < day]                                  # prior close only
    if len(s) < 200:
        return None
    ok = bool(s.close.iloc[-1] > s.close.tail(200).mean())
    _SPYGATE[day] = ok
    return ok


def sheet_entries():
    """{ticker: [entry dates]} from the HTF Google Sheet (Current Positions + History = real fills), or None when the
    sheet can't be read (then nothing is marked traded and no R1 is raised). positions.view is cached 60 s."""
    try:
        import positions
        v = positions.view()
    except Exception as exc:  # noqa: BLE001
        print("sheet read failed (traded check skipped):", exc)
        return None
    out = {}
    for r in list(v.get("positions") or []) + list(v.get("closed") or []):
        if r.get("ticker") and r.get("entry_date"):
            out.setdefault(r["ticker"], []).append(r["entry_date"][:10])
    return out


def _r1_state(df, it, asof):
    """2027-01-01 rule: a break of R1 + 1c WITHOUT a fill keeps the flag armed and moves R1 up to the highest high since
    the break (it ratchets on every new high). Returns (r1 now, first break day or None, day of that high or None).
    Derived from price each time from the original R1, so viewing an older day shows the R1 of that day."""
    r1o = float(it.get("r1_orig") or it["r1"])
    after = df[(df.date > it["armed_on"]) & (df.date <= asof)]
    hit = after[after.high >= round(r1o + 0.01, 2)]
    if not len(hit):
        return r1o, None, None
    first = hit.date.iloc[0]
    tail = after[after.date >= first]
    k = tail.high.values.argmax()
    return float(tail.high.iloc[k]), first, tail.date.iloc[k]


def armed_view(mode, asof):
    """Active / touched / traded / watch / history items as of asof, with order preview, context and trade state.

    2027-01-01: "touched" no longer disarms. A break of R1 that the bot did NOT fill (SPY gate off, no fill after 10:00,
    earnings...) stays armed with R1 raised to the high of day (Touched R1 section, still sent to the sheet). A real fill
    (a row on the sheet's Current Positions / History with an entry date on/after the arm date) = status "traded"
    (Traded section, UT tag). Items auto-disarmed under the old rule keep status "touched" and show in History."""
    s = settings()
    risk_usd = s["account"] * s["risk_pct"] / 100
    lists = lists_for(asof) if asof in set(scan_dates()) else {"badges": {}, "lists": {}}
    caps = {r["ticker"]: r for v in lists["lists"].values() for r in v}
    active, watch, hist, events, touched, traded = [], [], [], [], [], []
    latest = scan_dates()[-1] if scan_dates() else asof
    cut30 = d10(pd.Timestamp(asof) - pd.Timedelta(days=30))
    persist = mode == "live" and asof == latest
    ents = sheet_entries() if mode == "live" else {}
    upd = {}                                             # id -> fields to save (live list, latest day only)
    preload([i["ticker"] for i in _load(mode) if i["armed_on"] <= asof], asof)
    for it in _load(mode):
        if it["armed_on"] > asof:
            continue                                     # armed after the replay date: hide
        df = bars_for(it["ticker"], asof)
        if df is None or df.empty:
            continue
        a = adr14(df)
        win_end = _window_end(it["armed_on"])
        left = max(0, WINDOW_SESSIONS - _sessions_between(it["armed_on"], asof))
        last = float(df.close.iloc[-1])
        st0 = it["status"]
        r1, first, hod_day = (_r1_state(df, it, asof) if st0 in ("armed", "traded") else (it["r1"], None, None))
        if st0 == "traded" and it.get("traded_on", "") > asof:
            st0 = "armed"                                # viewing a day before the fill: it was still armed then
        trig = round(r1 + 0.01, 2)
        stop = trig * (1 - STOP_ADR * a) if a else None
        rps = trig - stop if stop else None
        shares = int(risk_usd // rps) if rps and rps > 0 else None
        nxt = next((d for d in earnings(it["ticker"]) if d > asof), None)
        row = dict(it, r1=r1, r1_orig=float(it.get("r1_orig") or it["r1"]), last=last, last_date=df.date.iloc[-1],
                   pct_to_r1=trig / last - 1, sessions_left=left,
                   r1_days=_sessions_between(it["r1_date"], asof),   # trading days since the R1 candle
                   window_end=win_end, adr=a, trigger=trig, stop=stop, stop_pct=(1 - stop / trig) if stop else None,
                   shares=shares, position=shares * trig if shares else None, risk_usd=risk_usd,
                   earnings_next=nxt, earnings_in_window=bool(nxt and nxt <= _soon(asof)),
                   badges=lists["badges"].get(it["ticker"], []),
                   mktcap=caps.get(it["ticker"], {}).get("mktcap"), bucket=caps.get(it["ticker"], {}).get("bucket"))
        if st0 == "disarmed":
            if it.get("was") == "watch":
                continue
            if mode == "live" and it.get("updated", "")[:10] >= asof:     # disarmed since the latest scan day
                events.append({"kind": "disarmed", "ticker": it["ticker"], "id": it["id"], "pattern": it["pattern"]})
            continue                                     # hand disarms no longer go to History
        if st0 == "watch":
            watch.append(row)
            continue
        if st0 == "touched":                             # old rule (before 2027-01-01): auto-disarmed on the touch
            xd = it.get("touched_on")
            if xd and xd > asof:
                xd = None
            row.update(state="TOUCHED" if xd else "WAITING", crossed_on=xd,
                       crossed_spy_ok=spy_gate(xd) if xd else None, since_cross=(last / trig - 1) if xd else None)
            tr_on = min((e for e in (ents or {}).get(it["ticker"], []) if it["armed_on"] <= e <= asof), default=None) if xd else None
            if tr_on:                                    # it was really filled: Traded (display only, status unchanged)
                row.update(state="TRADED", traded_on=tr_on)
                if tr_on >= cut30:
                    traded.append(row)
            elif xd and xd >= cut30:
                hist.append(row)
            elif not xd:
                active.append(row)
            continue
        # a real fill on the sheet since the arm date -> traded
        tr_on = it.get("traded_on") if st0 == "traded" else None
        if not tr_on and ents:
            tr_on = min((e for e in ents.get(it["ticker"], []) if it["armed_on"] <= e <= asof), default=None)
        if tr_on:
            row.update(state="TRADED", traded_on=tr_on, crossed_on=first,
                       crossed_spy_ok=spy_gate(first) if first else None, since_cross=(last / trig - 1) if first else None)
            if tr_on >= cut30:
                traded.append(row)
            if tr_on == asof:
                events.append({"kind": "traded", "ticker": it["ticker"], "id": it["id"], "pattern": it["pattern"]})
            if persist and st0 != "traded":
                upd[it["id"]] = {"status": "traded", "traded_on": tr_on, "ut": True}
            continue
        if first:                                        # broke R1, no fill: stays armed, R1 = high since the break
            row.update(state="TOUCHED", crossed_on=first, touched_on=first, r1_hod_day=hod_day,
                       crossed_spy_ok=spy_gate(first), since_cross=last / trig - 1, sheet_unknown=ents is None)
            touched.append(row)
            active.append(row)                           # still armed: grid markers, counts, the sheet upload
            if first == asof:
                events.append({"kind": "crossed", "ticker": it["ticker"], "id": it["id"], "pattern": it["pattern"],
                               "spy_ok": row["crossed_spy_ok"], "close_vs_trig": last / trig - 1})
            elif hod_day == asof:
                events.append({"kind": "raised", "ticker": it["ticker"], "id": it["id"], "pattern": it["pattern"]})
            if persist and ents is not None and (abs(float(it["r1"]) - r1) > 1e-9 or not it.get("touched_on")):
                upd[it["id"]] = {"r1": r1, "r1_orig": row["r1_orig"], "touched_on": first, "r1_hod_day": hod_day}
            continue
        row.update(state="WAITING", crossed_on=None, crossed_spy_ok=None, since_cross=None)
        active.append(row)
    if upd:
        with LOCK:                                      # re-read so a concurrent arm / disarm isn't lost
            items = _load(mode)
            for x in items:
                u = upd.get(x["id"])
                if u and x.get("status") in ("armed", "traded"):
                    x.update({k: v for k, v in u.items() if k != "ut"}, updated=datetime.now().isoformat(timespec="seconds"))
            _save(mode, items)
        for t in {x["ticker"] for x in items if upd.get(x["id"], {}).get("ut")}:
            tag_touched_ut(t)                           # UT only on a real fill (2027-01-01)
    active.sort(key=lambda x: x["armed_on"])
    hist.sort(key=lambda x: x.get("crossed_on") or "", reverse=True)
    seen = set()                                        # one fill can match two arms of the same ticker: keep the newest
    traded = [x for x in sorted(traded, key=lambda x: x["armed_on"], reverse=True)
              if not ((x["ticker"], x["traded_on"]) in seen or seen.add((x["ticker"], x["traded_on"])))]
    traded.sort(key=lambda x: x.get("traded_on") or "", reverse=True)
    touches = {}                                        # latest R1 break per ticker (any age): grid info + chart arrow
    for x in _load(mode):
        d = x.get("touched_on") or (x.get("traded_on") if x.get("status") == "traded" else None)
        if x.get("status") in ("touched", "armed", "traded") and d and d <= asof and d > touches.get(x["ticker"], ["", 0])[0]:
            touches[x["ticker"]] = [d, x.get("r1_orig") or x.get("r1")]
    return {"active": active, "touched": touched, "traded": traded, "watch": watch, "history": hist, "events": events,
            "spy_ok": spy_gate(asof), "settings": s, "asof": asof, "mode": mode, "touches": touches,
            "sheet_ok": ents is not None}


class Ready(list):
    """A list already free of NaN / inf / numpy values: clean() passes it through (it was most of a chart's load time)."""


def _bar_rows(df):
    cols = df[["open", "high", "low", "close", "volume"]]
    rows = [list(r) for r in zip(df.date.tolist(), *(cols[c].tolist() for c in cols))]
    return Ready(rows) if np.isfinite(cols.to_numpy(dtype=float)).all() else rows


def chart_payload(ticker, asof):
    df = bars_for(ticker, asof)
    if df is None:
        return None
    a = adr14(df)
    return {"ticker": ticker, "asof": asof,
            "bars": _bar_rows(df),
            "earnings": [d for d in earnings(ticker) if df.date.iloc[0] <= d <= asof],
            "earnings_next": next((d for d in earnings(ticker) if d > asof), None),
            "flags": past_flags(ticker, asof, df), "adr": a}


def clean(o):
    if isinstance(o, Ready):
        return o
    if isinstance(o, float):
        return None if (math.isnan(o) or math.isinf(o)) else o
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if isinstance(o, np.floating):
        return clean(float(o))
    if isinstance(o, (np.integer, np.bool_)):
        return o.item()
    return o


# ------------------------------------------------------------------ daily summary (per scan day: who moved where)
LIST_LABEL = {f"{w}_{b}": f"{w.upper()} {b.capitalize()}" for w in WINDOWS for b, _, _ in BUCKETS}


def _on_lists(day):
    """{ticker: ["1M Small", ...]} for the Today lists (rank <= TOP_N) of one scan day."""
    r = _rows_for(day)
    out = {}
    if r is None or r.empty:
        return out
    for w in WINDOWS:
        col = f"rank_{w}"
        if col not in r:
            continue
        for row in r[r[col].notna()].itertuples():
            out.setdefault(row.ticker, []).append(LIST_LABEL[f"{w}_{row.bucket}"])
    return out


def _grad_from(day):
    pos = TD.searchsorted(pd.Timestamp(day))
    return d10(TD[max(0, pos - GRAD_SESSIONS)].date())


def _follow(tickers, day, upto):
    """% from the close on `day` to the close on `upto`, plus the best high in between (run-up), from the store."""
    out = {}
    if not tickers or day >= upto:
        return out
    from htf_backtest.market_store import read_retry     # waits out the updater's file swap
    base = {t: re.split(r"[.^]", t)[0] for t in tickers}
    frames = []
    for y in range(int(day[:4]), int(upto[:4]) + 1):
        p = os.path.join(DATA, "market_daily", f"{y}.parquet")
        if os.path.exists(p):
            frames.append(read_retry(lambda: pd.read_parquet(p, columns=["date", "ticker", "high", "close"],
                                                             filters=[("ticker", "in", sorted(set(base.values())))])))
    if not frames:
        return out
    m = pd.concat(frames)
    m = m[(m.date >= day) & (m.date <= upto)].sort_values("date")
    for t, b in base.items():
        g = m[m.ticker == b]
        if len(g) < 2 or g.date.iloc[0] != day:
            continue
        c0 = float(g.close.iloc[0])
        if c0 <= 0:
            continue
        out[t] = {"chg": float(g.close.iloc[-1]) / c0 - 1, "runup": float(g.high.iloc[1:].max()) / c0 - 1,
                  "through": g.date.iloc[-1]}
    return out


_RNOW = {}


def returns_now(day, n=63):
    """{store ticker: Close(day)/Open(n sessions earlier) - 1} for every stock -- the scan's own return formula, but as of
    `day` for everyone (the Backlog's list return is from its last list day, often months old). 2026-12-29."""
    key = (day, n, _store_sig())
    if key in _RNOW:
        return _RNOW[key]
    from htf_backtest.market_store import read_retry
    frames = []
    for y in (int(day[:4]) - 1, int(day[:4])):
        p = os.path.join(DATA, "market_daily", f"{y}.parquet")
        if os.path.exists(p):
            frames.append(read_retry(lambda p=p: pd.read_parquet(p, columns=["date", "ticker", "open", "close"])))
    out = {}
    if frames:
        m = pd.concat(frames)
        m = m[m.date <= day]
        dates = sorted(m.date.unique())
        if len(dates) > n:
            d0, d1 = dates[-1 - n], dates[-1]
            o = m[m.date == d0].set_index("ticker").open
            c = m[m.date == d1].set_index("ticker").close
            r = (c / o - 1).dropna()
            # a one-day jump > 4x or < 1/4 inside the window = an unadjusted (reverse) split or broken penny data: leave out
            w = m[(m.date >= d0) & (m.date <= d1)].sort_values("date")
            j = w.close / w.groupby("ticker").close.shift()
            bad = set(w.ticker[(j > 4) | (j < 0.25)])
            out = {t: round(float(v), 4) for t, v in r.items() if o.get(t, 0) > 0 and t not in bad}
    _RNOW.clear()
    _RNOW[key] = out
    return out


_SCACHE = {}


def day_summary(day, mode="live"):
    ds = scan_dates()
    if day not in ds:
        raise ValueError("not a scan day")
    upto = ds[-1]
    key = (day, mode, upto, _raw_sig(), os.path.getmtime(MOVED) if os.path.exists(MOVED) else 0,
           os.path.getmtime(ARMED[mode]) if os.path.exists(ARMED[mode]) else 0)
    if key not in _SCACHE:
        if len(_SCACHE) > 60:
            _SCACHE.clear()
        _SCACHE[key] = _day_summary(day, mode, upto, ds)
    return _SCACHE[key]


def _day_summary(day, mode, upto, ds):
    i = ds.index(day)
    prev = ds[i - 1] if i else None
    now, before = _on_lists(day), (_on_lists(prev) if prev else {})
    first_d, first_p = _grad_from(day), (_grad_from(prev) if prev else None)
    a = _all_lists()
    past = a[a.date < day]
    last_seen = past.groupby("ticker").date.max()
    moved = _moved_all()

    new_first, back_grad, back_backlog, out_grad, aged = [], [], [], [], []
    for t, lists in now.items():
        if t in before:
            continue
        ls = last_seen.get(t)
        row = {"ticker": t, "lists": lists}
        if ls is None:
            new_first.append(row)
        else:
            row["last_seen"] = ls
            mv = moved.get(t)
            sent_back = mv and mv["asof"] < day and ls <= mv["asof"]
            (back_grad if ls >= first_d and not sent_back else back_backlog).append(row)
    for t, lists in before.items():
        if t not in now:
            out_grad.append({"ticker": t, "lists": lists})
    if first_p:
        # aged out: last list day fell out of the 63-session window today (and it isn't back today)
        for t, ls in last_seen.items():
            if first_p <= ls < first_d and t not in now and not _gone(t, day):
                aged.append({"ticker": t, "last_seen": ls, "why": "63 sessions"})
    for t, v in moved.items():
        if v["asof"] == day and t not in now:
            aged.append({"ticker": t, "last_seen": last_seen.get(t), "why": "moved by hand"})

    # R1 crossings from the armed list (price facts; tagged with the SPY gate - no simulated trades)
    trades = []
    gate = spy_gate(day)
    for it in _load(mode):
        if it["armed_on"] > day or it.get("status") == "watch" or (it.get("status") == "disarmed" and it.get("was") == "watch"):
            continue
        if it.get("status") == "disarmed" and it.get("updated", "")[:10] < day:
            continue                                    # disarmed before this day: no longer working
        df = bars_for(it["ticker"], upto)
        if df is None or df.empty:
            continue
        d = df[df.date <= day].reset_index(drop=True)
        if d.empty or d.date.iloc[-1] != day:
            continue
        if _crossed_on(d, it, day) == day:
            trades.append({"ticker": it["ticker"], "pattern": it["pattern"], "r1": it["r1"], "kind": "Crossed R1",
                           "spy_ok": gate, "trigger": round(it["r1"] + 0.01, 2)})

    groups = {"new": new_first, "back_grad": back_grad, "back_backlog": back_backlog, "out_grad": out_grad,
              "aged": aged, "trades": trades}
    fol = _follow(sorted({r["ticker"] for g in groups.values() for r in g}), day, upto)
    for g in groups.values():
        for r in g:
            r.update(fol.get(r["ticker"], {}))
        g.sort(key=lambda r: -(r.get("chg") if r.get("chg") is not None else -9))
    counts = {k: len(v) for k, v in groups.items()}
    counts["today"] = len(now)
    return {"date": day, "prev": prev, "next": ds[i + 1] if i + 1 < len(ds) else None, "upto": upto,
            "counts": counts, "groups": groups}
