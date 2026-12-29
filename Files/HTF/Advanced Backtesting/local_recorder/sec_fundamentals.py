"""
Fundamentals for the screener's info box, from SEC EDGAR (free, public; 2026-12-29).

Sources (all data.sec.gov / www.sec.gov, max ~8 requests/s, the SEC asks for <= 10):
  company_tickers.json            ticker -> CIK
  submissions/CIK##########.json  SIC code -> industry / sector, company name (fetched once, refreshed every ~180 days)
  api/xbrl/companyfacts/CIK...    every number the company reported in its 10-Q / 10-K (XBRL), with period + filed date

The SEC blocks requests without a contact in the User-Agent. Put one line in the repo-root .env
(or Files/Buyable Gap Up/.env):
  SEC_USER_AGENT=Your Name your@email.com
(it is read here and sent only to sec.gov).

Incremental: a company is pulled once, then again only when it has reported -- an earnings date (screener_data.earnings:
history + Alpha Vantage calendar) on/after the last pull with no 10-Q/10-K filed since -- re-checked daily for
60 days (measured 2026-12-29: 10-Q filed same day 62%, within 1 day 77%, 1 week 88%, 3 weeks 97%) (the 10-Q lands days to weeks after the press release), plus a safety re-pull every 100 days.

Fields (quarterly values: 3-month facts; missing quarters derived from year-to-date facts, e.g. Q4 = FY - 9M):
  rev_q_yoy / ni_q_yoy / eps_dil_q_yoy   latest quarter vs the same quarter a year earlier
  fcf_ttm_yoy                            (operating cash flow - capex), last 4 quarters vs the 4 before
  roe_ttm                                net income TTM / average equity (latest, 4 quarters earlier)
  pe                                     last close / diluted EPS TTM (USD filers only; blank when EPS <= 0)
  div_yield                              dividends per share TTM / last close
  eps_basic_ttm, rev_fy, ni_fy, fcf_fy   last 4 quarters / last fiscal year (10-K)
  sector, industry                       from the SIC code (industry = SEC's description)
Growth = (now - before) / |before|.

Usage (from local_recorder):
  ../../../../.venv/Scripts/python.exe sec_fundamentals.py                 # refresh what's due, write the output
  ../../../../.venv/Scripts/python.exe sec_fundamentals.py --tickers CSTL,NVDA --force --show
Output: Files/HTF/backtest_data/sec/fundamentals.json  (cache in backtest_data/sec/, gitignored)
"""
import argparse
import gzip
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import requests
from dotenv import dotenv_values

HERE = os.path.dirname(os.path.abspath(__file__))
HTF = os.path.dirname(os.path.dirname(HERE))
ROOT = os.path.dirname(os.path.dirname(HTF))
OUT_DIR = os.path.join(HTF, "backtest_data", "sec")
FACTS = os.path.join(OUT_DIR, "facts")
SUBS = os.path.join(OUT_DIR, "subs")
STATE = os.path.join(OUT_DIR, "state.json")
OUT = os.path.join(OUT_DIR, "fundamentals.json")
TICKERS_FILE = os.path.join(OUT_DIR, "company_tickers.json")

RECHECK_DAYS, AFTER_EARN_DAYS, SAFETY_DAYS, SUBS_DAYS = 1, 60, 100, 180   # re-check daily after earnings (2026-12-29)

# tag priority per field; per period the first tag that has it wins (companies switch tags over the years)
TAGS = {
    "rev": [("us-gaap", "Revenues"), ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
            ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax"), ("us-gaap", "SalesRevenueNet"),
            ("us-gaap", "SalesRevenueGoodsNet"), ("us-gaap", "SalesRevenueServicesNet"),
            ("us-gaap", "RevenuesNetOfInterestExpense"), ("ifrs-full", "Revenue")],
    "ni": [("us-gaap", "NetIncomeLoss"), ("us-gaap", "NetIncomeLossAvailableToCommonStockholdersBasic"),
           ("us-gaap", "ProfitLoss"), ("ifrs-full", "ProfitLossAttributableToOwnersOfParent"), ("ifrs-full", "ProfitLoss")],
    "eps_dil": [("us-gaap", "EarningsPerShareDiluted"), ("us-gaap", "EarningsPerShareBasicAndDiluted"),
                ("ifrs-full", "DilutedEarningsLossPerShare")],
    "eps_basic": [("us-gaap", "EarningsPerShareBasic"), ("us-gaap", "EarningsPerShareBasicAndDiluted"),
                  ("ifrs-full", "BasicEarningsLossPerShare")],
    "ocf": [("us-gaap", "NetCashProvidedByUsedInOperatingActivities"),
            ("us-gaap", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"),
            ("ifrs-full", "CashFlowsFromUsedInOperatingActivities")],
    "capex": [("us-gaap", "PaymentsToAcquirePropertyPlantAndEquipment"), ("us-gaap", "PaymentsToAcquireProductiveAssets"),
              ("us-gaap", "PaymentsForCapitalImprovements"),
              ("ifrs-full", "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities")],
    "dps": [("us-gaap", "CommonStockDividendsPerShareDeclared"), ("us-gaap", "CommonStockDividendsPerShareCashPaid")],
    "equity": [("us-gaap", "StockholdersEquity"),
               ("us-gaap", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
               ("ifrs-full", "EquityAttributableToOwnersOfParent"), ("ifrs-full", "Equity")],
}
PER_SHARE = {"eps_dil", "eps_basic", "dps"}


# ---------------------------------------------------------------- http
class Sec:
    def __init__(self):
        ua = (dotenv_values(os.path.join(ROOT, ".env")).get("SEC_USER_AGENT")
              or dotenv_values(os.path.join(ROOT, "Files", "Buyable Gap Up", ".env")).get("SEC_USER_AGENT")
              or os.environ.get("SEC_USER_AGENT") or "").strip()
        if not ua:                            # an 'Email=' line in Buyable Gap Up/.env (user 2026-12-29)
            em = (dotenv_values(os.path.join(ROOT, "Files", "Buyable Gap Up", ".env")).get("Email") or "").strip()
            ua = f"HTF-screener {em}" if "@" in em else ""
        if not ua:
            sys.exit("SEC_USER_AGENT missing: add a line 'SEC_USER_AGENT=Your Name your@email.com' to the repo-root .env "
                     "(the SEC blocks requests without a contact).")
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": ua, "Accept-Encoding": "gzip, deflate"})
        self.last = 0.0
        self.n = 0
        self.lock = threading.Lock()

    def get(self, url):
        for k in range(5):
            with self.lock:                   # one request start every 0.125 s across all threads (= 8/s; SEC max 10/s)
                wait = self.last + 0.125 - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.last = time.time()
            try:
                r = self.s.get(url, timeout=60)
            except requests.RequestException:
                time.sleep(2 ** k)
                continue
            self.n += 1
            if r.status_code == 404:
                return None
            if r.status_code in (429, 500, 502, 503):
                time.sleep(5 * (k + 1))
                continue
            if r.status_code == 403:
                sys.exit(f"SEC refused the request (403) for {url}: check SEC_USER_AGENT in .env (name + email).")
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"SEC: gave up on {url}")


def _load(p, default):
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    return default


def _save(p, obj):
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, p)


def ticker_map(sec, force=False):
    """{TICKER: cik}; SEC writes class shares with '-' (BRK-B), the screener with '.'."""
    if force or not os.path.exists(TICKERS_FILE) or time.time() - os.path.getmtime(TICKERS_FILE) > 7 * 86400:
        j = sec.get("https://www.sec.gov/files/company_tickers.json")
        if j:
            _save(TICKERS_FILE, j)
    j = _load(TICKERS_FILE, {})
    m = {}
    for v in j.values():                     # first (largest) entry wins when a ticker repeats
        m.setdefault(v["ticker"].upper().replace("-", "."), int(v["cik_str"]))
    return m


def facts_path(cik):
    return os.path.join(FACTS, f"CIK{cik:010d}.json.gz")


def load_facts(cik):
    p = facts_path(cik)
    if not os.path.exists(p):
        return None
    with gzip.open(p, "rt", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- periods
def _d(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def _series(facts, field):
    """Per tag in priority order: {'dur': {(start, end): (val, filed, form)}, 'inst': {end: (val, filed, form)}}; the
    latest filed value per period wins (restatements). Returns (list of per-tag dicts, unit)."""
    out, unit_used = [], None
    for tax, tag in TAGS[field]:
        node = facts.get("facts", {}).get(tax, {}).get(tag)
        if not node:
            continue
        units = node.get("units", {})
        want = [u for u in units if (u.endswith("/shares") if field in PER_SHARE else "/" not in u)]
        if not want:
            continue
        u = "USD/shares" if "USD/shares" in want else "USD" if "USD" in want else want[0]
        if unit_used and u != unit_used:
            continue                          # don't mix currencies across tags
        unit_used = unit_used or u
        dur, inst = {}, {}
        for x in units[u]:
            if x.get("form") not in ("10-Q", "10-K", "10-Q/A", "10-K/A", "20-F", "40-F", "6-K", "20-F/A", "40-F/A"):
                continue
            rec = (x["val"], x.get("filed", ""), x.get("form", ""))
            if "start" in x:
                k = (x["start"], x["end"])
                if k not in dur or rec[1] > dur[k][1]:
                    dur[k] = rec
            else:
                if x["end"] not in inst or rec[1] > inst[x["end"]][1]:
                    inst[x["end"]] = rec
        out.append({"dur": dur, "inst": inst})
    return out, unit_used


def quarters(facts, field):
    """{quarter end: value} -- direct 3-month facts, plus quarters derived from two cumulative facts with the same start
    that differ by one quarter (YTD cash flows, FY - 9M = Q4). Per quarter end, the highest-priority tag wins."""
    tags, unit = _series(facts, field)
    merged = {}
    for t in tags:
        q = {}
        byst = {}
        for (s, e), (v, filed, form) in t["dur"].items():
            n = (_d(e) - _d(s)).days
            if 80 <= n <= 100:
                q[e] = v
            byst.setdefault(s, []).append((e, n, v))
        for s, lst in byst.items():
            lst.sort()
            for i in range(1, len(lst)):
                (e0, n0, v0), (e1, n1, v1) = lst[i - 1], lst[i]
                if 80 <= n1 - n0 <= 100 and e1 not in q:
                    q[e1] = v1 - v0
        for e, v in q.items():
            merged.setdefault(e, v)
    return dict(sorted(merged.items())), unit


def annual(facts, field):
    """{fiscal-year end: value} from ~12-month facts."""
    tags, unit = _series(facts, field)
    merged = {}
    for t in tags:
        for (s, e), (v, filed, form) in t["dur"].items():
            if 350 <= (_d(e) - _d(s)).days <= 380:
                merged.setdefault(e, v)
    return dict(sorted(merged.items())), unit


def instants(facts, field):
    tags, unit = _series(facts, field)
    merged = {}
    for t in tags:
        for e, (v, filed, form) in t["inst"].items():
            merged.setdefault(e, v)
    return dict(sorted(merged.items())), unit


def _near(series, end, days, tol=20):
    """Value whose period end is ~`days` before `end` (+-tol)."""
    target = _d(end) - timedelta(days=days)
    best = None
    for e, v in series.items():
        g = abs((_d(e) - target).days)
        if g <= tol and (best is None or g < best[0]):
            best = (g, e, v)
    return (best[1], best[2]) if best else (None, None)


def ttm(q, end):
    """Sum of the 4 quarters ending at `end`, only when they are consecutive (~91 days apart)."""
    vals, e = [], end
    for k in range(4):
        if e not in q:
            return None
        vals.append(q[e])
        if k < 3:
            pe, _ = _near(q, e, 91, 15)
            if pe is None:
                return None
            e = pe
    return sum(vals)


def growth(now, before):
    if now is None or before is None or before == 0:
        return None
    return (now - before) / abs(before)


def compute(facts, close=None):
    r = {}
    rev, cur = quarters(facts, "rev")
    ni, _ = quarters(facts, "ni")
    epsd, _ = quarters(facts, "eps_dil")
    epsb, _ = quarters(facts, "eps_basic")
    ocf, _ = quarters(facts, "ocf")
    capex, _ = quarters(facts, "capex")
    dps, _ = quarters(facts, "dps")
    eq, _ = instants(facts, "equity")
    r["currency"] = (cur or "USD").split("/")[0]
    ends = sorted(set(rev) | set(ni) | set(epsd))
    last = ends[-1] if ends else None
    r["period_end"] = last
    rev_a, _ = annual(facts, "rev")
    ni_a, _ = annual(facts, "ni")
    ocf_a, _ = annual(facts, "ocf")
    cap_a, _ = annual(facts, "capex")
    fy = max([*rev_a, *ni_a, *ocf_a]) if (rev_a or ni_a or ocf_a) else None
    r["fy_end"] = fy
    r["rev_fy"] = rev_a.get(fy) if fy else None
    r["ni_fy"] = ni_a.get(fy) if fy else None
    r["fcf_fy"] = (ocf_a[fy] - cap_a.get(fy, 0.0)) if fy and fy in ocf_a else None
    if not last:                              # annual-only filers (20-F / 40-F): FY values, no quarterly growth
        return _rounded(r)

    def qyoy(s):
        if last not in s:
            return None, None, None
        pe, pv = _near(s, last, 364)
        return growth(s[last], pv), s[last], pv

    r["rev_q_yoy"], r["rev_q"], r["rev_q_prev"] = qyoy(rev)
    r["ni_q_yoy"], r["ni_q"], r["ni_q_prev"] = qyoy(ni)
    r["eps_dil_q_yoy"], r["eps_dil_q"], r["eps_dil_q_prev"] = qyoy(epsd)

    fcf = {e: ocf[e] - capex.get(e, 0.0) for e in ocf} if ocf else {}
    f_now = ttm(fcf, last) if fcf else None
    pe_, _ = _near(fcf, last, 364) if fcf else (None, None)
    f_before = ttm(fcf, pe_) if pe_ else None
    r["fcf_ttm"], r["fcf_ttm_yoy"] = f_now, growth(f_now, f_before)

    ni_ttm = ttm(ni, last)
    r["ni_ttm"] = ni_ttm
    e_now = eq.get(last)
    if e_now is None:
        e_now = _near(eq, last, 0, 10)[1]
    e_before = _near(eq, last, 364)[1]
    avg_eq = (e_now + e_before) / 2 if (e_now is not None and e_before is not None) else e_now
    r["roe_ttm"] = ni_ttm / avg_eq if (ni_ttm is not None and avg_eq and avg_eq > 0) else None

    eps_ttm = ttm(epsd, last)
    r["eps_dil_ttm"] = eps_ttm
    r["eps_basic_ttm"] = ttm(epsb, last)
    usd = r["currency"] == "USD"
    r["pe"] = close / eps_ttm if (usd and close and eps_ttm and eps_ttm > 0) else None
    d_ttm = ttm(dps, last) if dps else None
    r["div_yield"] = d_ttm / close if (usd and close and d_ttm and d_ttm > 0) else (0.0 if usd and close and not dps else None)

    return _rounded(r)


def _rounded(r):
    """Trim float noise from the quarter derivations (2.1000000000000005 -> 2.1)."""
    return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in r.items()}


# ---------------------------------------------------------------- sector from SIC
SECTORS = [  # (lo, hi, sector) -- first match wins; roughly TradingView's sector names
    (2830, 2836, "Health Technology"), (3841, 3851, "Health Technology"), (8000, 8099, "Health Services"),
    (3570, 3579, "Electronic Technology"), (3600, 3699, "Electronic Technology"), (3810, 3829, "Electronic Technology"),
    (7370, 7379, "Technology Services"), (4800, 4899, "Communications"), (4900, 4999, "Utilities"),
    (1300, 1399, "Energy Minerals"), (2900, 2999, "Energy Minerals"), (1000, 1499, "Non-Energy Minerals"),
    (3300, 3399, "Non-Energy Minerals"), (2800, 2899, "Process Industries"), (2600, 2699, "Process Industries"),
    (3710, 3716, "Consumer Durables"), (3720, 3729, "Electronic Technology"), (3760, 3769, "Electronic Technology"),
    (3700, 3799, "Producer Manufacturing"), (3500, 3599, "Producer Manufacturing"), (3400, 3499, "Producer Manufacturing"),
    (2000, 2199, "Consumer Non-Durables"), (2200, 2399, "Consumer Non-Durables"), (2840, 2844, "Consumer Non-Durables"),
    (2500, 2599, "Consumer Durables"), (3900, 3999, "Consumer Durables"), (2000, 3999, "Producer Manufacturing"),
    (1500, 1799, "Industrial Services"), (4000, 4799, "Transportation"), (5000, 5199, "Distribution Services"),
    (5200, 5999, "Retail Trade"), (6000, 6799, "Finance"), (7000, 7099, "Consumer Services"),
    (7800, 7999, "Consumer Services"), (8200, 8299, "Consumer Services"), (5800, 5813, "Consumer Services"),
    (7300, 7399, "Commercial Services"), (8700, 8799, "Commercial Services"), (100, 999, "Process Industries"),
    (7000, 8999, "Commercial Services"),
]


def sector_of(sic):
    try:
        s = int(sic)
    except (TypeError, ValueError):
        return None
    for lo, hi, name in SECTORS:
        if lo <= s <= hi:
            return name
    return "Miscellaneous"


# ---------------------------------------------------------------- refresh
def last_closes():
    """{ticker: last close} from the all-stock daily store (one year file)."""
    sys.path.insert(0, HTF)
    import pandas as pd
    d = os.path.join(HTF, "backtest_data", "market_daily")
    ys = sorted(f for f in os.listdir(d) if f.endswith(".parquet"))
    if not ys:
        return {}
    df = pd.read_parquet(os.path.join(d, ys[-1]), columns=["ticker", "date", "close"])
    df = df.sort_values("date").groupby("ticker").tail(1)
    return dict(zip(df.ticker, df.close.astype(float)))


def universe():
    """Every ticker the screener can show (Today / Graduates / Backlog), not delisted."""
    sys.path.insert(0, HERE)
    import screener_data as SD
    a = SD._all_lists()
    today = date.today().isoformat()
    return sorted(t for t in a.ticker.unique() if not SD._gone(t, today)), SD


def due(st, earn_dates, today):
    """Should this company's facts be pulled again?"""
    if not st or not st.get("fetched"):
        return True
    fetched = _d(st["fetched"])
    if (today - fetched).days >= SAFETY_DAYS:
        return True
    if (today - fetched).days < RECHECK_DAYS:
        return False
    last_filed = st.get("last_filed") or "0000-00-00"
    for e in earn_dates:
        ed = _d(e)
        if ed <= today and (today - ed).days <= AFTER_EARN_DAYS and last_filed < e:
            return True               # reported, and no 10-Q / 10-K filed since: check again
    return False


def refresh(tickers=None, force=False, verbose=True):
    """Pull what's due and rewrite the output. The screener server calls this once a day after the morning update."""
    a = argparse.Namespace(tickers=",".join(tickers) if tickers else None, force=force, show=False)
    return _run(a, verbose)


_VIEW = {"mtime": None, "data": None}
KEEP = ("name", "sector", "industry", "currency", "period_end", "fy_end", "filed", "rev_q_yoy", "ni_q_yoy", "eps_dil_q_yoy",
        "eps_dil_q", "eps_dil_q_prev", "fcf_ttm_yoy", "roe_ttm", "pe", "div_yield", "eps_basic_ttm", "rev_fy", "ni_fy", "fcf_fy")


def view():
    """For the screener: {built, rows: {ticker: fields}}, plus `pending` = the earnings date when the ticker has reported
    but its 10-Q / 10-K isn't on EDGAR yet (the numbers shown are the quarter before)."""
    if not os.path.exists(OUT):
        return {"built": None, "rows": {}}
    m = os.path.getmtime(OUT)
    if _VIEW["mtime"] != m:
        d = _load(OUT, {"rows": {}})
        _VIEW.update(mtime=m, data={"built": d.get("built"),
                                    "rows": {t: {k: r.get(k) for k in KEEP if r.get(k) is not None} for t, r in d["rows"].items()}})
    data = _VIEW["data"]
    sys.path.insert(0, HERE)
    import screener_data as SD
    today = date.today().isoformat()
    rows = {}
    for t, r in data["rows"].items():
        try:
            past = [e for e in SD.earnings(t) if e <= today]
        except Exception:
            past = []
        if past and past[-1] > (r.get("filed") or "") and (date.today() - _d(past[-1])).days <= AFTER_EARN_DAYS:
            r = dict(r, pending=past[-1])
        rows[t] = r
    return {"built": data["built"], "rows": rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", help="comma list (default: the whole screener universe)")
    ap.add_argument("--force", action="store_true", help="pull again even if not due")
    ap.add_argument("--show", action="store_true", help="print the computed fields")
    return _run(ap.parse_args(), True)


def _run(a, verbose):
    os.makedirs(FACTS, exist_ok=True)
    os.makedirs(SUBS, exist_ok=True)
    sec = Sec()
    cmap = ticker_map(sec)
    tickers, SD = universe() if not a.tickers else ([t.strip().upper() for t in a.tickers.split(",") if t.strip()], None)
    if SD is None:
        sys.path.insert(0, HERE)
        import screener_data as SD
    state = _load(STATE, {})
    today = date.today()
    nomap = [t for t in tickers if t not in cmap]
    pulled = 0
    t0 = time.time()
    todo = [t for t in tickers if t in cmap]
    SD.earnings("SPY")                        # load the earnings table once, before the threads share it
    by_cik = {}
    for t in todo:                            # one pull per company (GOOG / GOOGL share a CIK)
        by_cik.setdefault(cmap[t], t)

    def work(cik, t):
        """Download one company (6 at a time; the shared limiter keeps the total under the SEC's rate)."""
        key = str(cik)
        st = dict(state.get(key, {}))
        got = False
        try:
            earn = SD.earnings(t)
        except Exception:
            earn = []
        if a.force or due(st, earn, today):
            j = sec.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json")
            if j is not None:
                with gzip.open(facts_path(cik), "wt", encoding="utf-8") as f:
                    json.dump(j, f)
                filed = [x.get("filed", "") for tax in j.get("facts", {}).values() for node in tax.values()
                         for us in node.get("units", {}).values() for x in us]
                st["last_filed"] = max(filed) if filed else None
            st["fetched"] = today.isoformat()
            st["has_facts"] = j is not None
            got = True
        sp = os.path.join(SUBS, f"{cik}.json")
        if not os.path.exists(sp) or (time.time() - os.path.getmtime(sp)) > SUBS_DAYS * 86400:
            s = sec.get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json") or {}
            _save(sp, {"name": s.get("name"), "sic": s.get("sic"), "sicDescription": s.get("sicDescription"),
                       "fiscalYearEnd": s.get("fiscalYearEnd")})
        return key, st, got

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(work, cik, t) for cik, t in by_cik.items()]
        for i, fu in enumerate(futs, 1):
            key, st, got = fu.result()
            state[key] = st
            pulled += got
            if i % 100 == 0:
                _save(STATE, state)
                if verbose:
                    print(f"  {i}/{len(futs)}  pulled {pulled}  {sec.n} requests  {time.time() - t0:.0f}s", flush=True)
    _save(STATE, state)

    closes = last_closes()
    old = _load(OUT, {}).get("rows", {}) if not a.tickers else _load(OUT, {}).get("rows", {})
    rows = dict(old)
    for t in todo:
        cik = cmap[t]
        sub = _load(os.path.join(SUBS, f"{cik}.json"), {})
        f = load_facts(cik)
        r = compute(f, closes.get(t)) if f else {}
        r.update(cik=cik, name=sub.get("name"), sic=sub.get("sic"), industry=(sub.get("sicDescription") or "").title() or None,
                 sector=sector_of(sub.get("sic")), filed=state.get(str(cik), {}).get("last_filed"),
                 fetched=state.get(str(cik), {}).get("fetched"))
        rows[t] = r
    _save(OUT, {"built": datetime.now().isoformat(timespec="seconds"), "rows": rows})
    msg = (f"SEC fundamentals: {len(todo)} tickers ({pulled} pulled, {sec.n} SEC requests, {time.time() - t0:.0f}s); "
          f"{len(nomap)} not in the SEC ticker list (foreign / funds / renamed): {', '.join(nomap[:15])}{' ...' if len(nomap) > 15 else ''}")
    if verbose:
        print(msg)
    if a.show:
        pct = lambda v: "–" if v is None else f"{v * 100:+.1f}%"
        big = lambda v: "–" if v is None else f"{v / 1e6:,.1f}M"
        for t in todo:
            r = rows[t]
            print(f"\n{t}  {r.get('name')}  | {r.get('sector')} / {r.get('industry')}  | qtr {r.get('period_end')} FY {r.get('fy_end')} {r.get('currency')}")
            print(f"  EPS dil q YoY {pct(r.get('eps_dil_q_yoy'))} ({r.get('eps_dil_q_prev')} -> {r.get('eps_dil_q')})   "
                  f"Rev q YoY {pct(r.get('rev_q_yoy'))} ({big(r.get('rev_q_prev'))} -> {big(r.get('rev_q'))})   "
                  f"NI q YoY {pct(r.get('ni_q_yoy'))}   FCF TTM YoY {pct(r.get('fcf_ttm_yoy'))}")
            print(f"  ROE TTM {pct(r.get('roe_ttm'))}   P/E {'–' if r.get('pe') is None else round(r['pe'], 1)}   Div yld {pct(r.get('div_yield'))}   "
                  f"EPS basic TTM {r.get('eps_basic_ttm')}   Rev FY {big(r.get('rev_fy'))}  NI FY {big(r.get('ni_fy'))}  FCF FY {big(r.get('fcf_fy'))}")
    return msg


if __name__ == "__main__":
    main()
