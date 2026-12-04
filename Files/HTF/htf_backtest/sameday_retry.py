"""Same-day re-try test (2026-12-04): after a LOSING exit, may the one re-try fire later that same session?

FINAL strategy only (E30M / 0.75 ADR / 20ma_touch / ref ladder), same engine as mgmt.py. Per flag:
  attempt 1 = the normal trade (orders for 15 sessions after setup_confirmed, like mgmt.py / the FINAL numbers).
  If it lost (realized_R < 0), two candidate re-tries are simulated:
    SAME = first fill on the EXIT session strictly after the exit bar, at that session's 30m-OR trigger
           (round_tick(max(OR high, R1) + 1c)), only after the OR window closes. If none that day, None.
    NEXT = mgmt.py's rule: first fill from the session after the exit through exit + 10 sessions.
  Variants scored afterwards (one re-try max, after a loss only):
    A  no re-try                       (the FINAL headline)
    B  next day onward (X10)           (the current rule / VPS spec)
    C  same day if it fills, else B    (the proposal)
    D  same day only
Scoring = the FINAL view: skip red hand labels, SPY prior close > 200d on EVERY entry (a blocked re-try is no trade),
every loss counted at R - 0.3 (slippage cushion). Flags whose needed re-try data is missing (DATA_SHORT) are dropped
from ALL variants so they're compared on the same flags.

    ../../.venv/Scripts/python.exe -m htf_backtest.sameday_retry [--limit N] [--workers 8]
"""
import argparse
import os
from concurrent.futures import ProcessPoolExecutor, as_completed

import numpy as np
import pandas as pd

from . import config
from .mgmt import WINDOW, REENTRY_MAX_SESSIONS, _nth_session_after

STRAT = ("30m", "0.75adr", "20ma_touch")
LOSS_EXTRA = 0.3


def _sameday_entry(mdf, r1, day, after_ts):
    """First buy-stop fill on `day` strictly after after_ts at that day's 30m-OR trigger (None if none)."""
    from . import entry as E
    bars = mdf[mdf.session_date == day]
    if bars.empty:
        return None
    open_ts = E._session_open(bars, day)
    rng = bars[bars.dt_et < open_ts + pd.Timedelta(minutes=30)]
    if rng.empty:
        return None
    or_high = float(rng.high.max())
    trigger = E.round_tick(max(or_high + config.TICK_SIZE, r1 + config.TICK_SIZE))
    cand = bars[(bars.dt_et > after_ts) & (bars.dt_et >= open_ts + pd.Timedelta(minutes=30))]
    if cand.empty:
        return None
    hit = (cand.open.to_numpy() > trigger) | (cand.high.to_numpy() >= trigger)
    if not hit.any():
        return None
    k = cand.index[int(hit.argmax())]
    bar = bars.loc[k]
    ref, reason = E._fill(bar, trigger)
    sessions = list(sorted(mdf.session_date.unique()))
    return E._result("30m", sessions, bars, k, bar, ref, reason, or_high, trigger, 30)


def _sim(ticker, ent, mdf, daily, sessions):
    """-> dict for one trade, or a status-only dict."""
    from . import partials as P, simulate as S, stops
    e, s, t = STRAT
    price = stops.stop_price(s, ent, daily)
    if price is None or price >= ent.entry_fill:
        return {"status": "INVALID_STOP"}
    mdf_e = mdf[mdf.session_date >= ent.entry_session_date]
    sess_e = [d for d in sessions if d >= ent.entry_session_date]
    try:
        r = P.simulate(ticker, ent, stops.as_ep_stop_type(price, ent.entry_fill), t, P.PartialCfg(), mdf_e, daily, sess_e,
                       force_exit="^" in ticker)
    except Exception as exc:  # noqa: BLE001
        return {"status": f"ERROR: {exc}"}
    ts = r.last_sale_timestamp
    return {"status": r.status, "entry_date": str(ent.entry_session_date), "entry_ts": str(ent.entry_timestamp),
            "R": r.realized_R, "exit_ts": ts, "exit_date": ts.date() if hasattr(ts, "date") else ts}


def _work(args):
    from . import entry as htf_entry, simulate as S
    from ep_backtest import config as ep_config
    ticker, f = args
    out = {"ticker": ticker, "flag_no": int(f.flag_no)}
    daily = S.daily_frame(ticker)
    if daily is None or pd.isna(f.r1_price):
        return {**out, "a1": "NO_DATA"}
    mdf, _ = S.minute_frame(ticker, S._d(f.setup_confirmed), S._d(max(f.final_flag_end, f.setup_confirmed)),
                            last_bar=daily.date.max())
    if mdf is None:
        return {**out, "a1": "NO_DATA"}
    conf = S._d(f.setup_confirmed)
    win_end = _nth_session_after(conf, WINDOW - 1)
    sessions = sorted(mdf.session_date.unique())
    covered = sessions[-1]
    dhigh = daily.set_index("date").high
    r1 = float(f.r1_price)
    ent = htf_entry.find_entry("30m", mdf, daily, r1, conf, win_end)
    if ent.entry_status != ep_config.STATUS_VALID_TRADE:
        return {**out, "a1": "NO_ENTRY"}
    t1 = _sim(ticker, ent, mdf, daily, sessions)
    out.update(a1=t1["status"], a1_date=t1.get("entry_date"), a1_R=t1.get("R"))
    if t1["status"] != "OK" or t1["R"] is None or t1["R"] >= 0 or t1["exit_date"] is None:
        return out
    xd, xts = t1["exit_date"], t1["exit_ts"]
    out["a1_exit_ts"] = str(xts)
    # SAME: later that exit session
    if xd > covered:
        out["same"] = "DATA_SHORT"
    else:
        se = _sameday_entry(mdf, r1, xd, pd.Timestamp(xts))
        if se is None:
            out["same"] = "NONE"
        else:
            ts_ = _sim(ticker, se, mdf, daily, sessions)
            out.update(same=ts_["status"], same_date=ts_.get("entry_date"), same_R=ts_.get("R"),
                       same_entry_ts=ts_.get("entry_ts"))
    # NEXT: mgmt.py's rule, from the session after the exit through exit + 10 sessions
    end = max(win_end, _nth_session_after(xd, REENTRY_MAX_SESSIONS))
    ne = htf_entry.find_entry("30m", mdf, daily, r1, xd, end)
    if ne.entry_status != ep_config.STATUS_VALID_TRADE:
        gap = dhigh[(dhigh.index > covered) & (dhigh.index <= end) & (dhigh.index > xd)]
        out["next"] = "DATA_SHORT" if end > covered and (gap > r1).any() else "NONE"
    else:
        tn = _sim(ticker, ne, mdf, daily, sessions)
        out.update(next=tn["status"], next_date=tn.get("entry_date"), next_R=tn.get("R"),
                   next_gap=int(((pd.Series(sessions) > xd) & (pd.Series(sessions) <= ne.entry_session_date)).sum()))
    return out


def seq(r, dates):
    o = np.argsort(np.asarray(dates), kind="stable")
    r = np.asarray(r, float)[o]
    if not len(r):
        return {}
    eq = np.cumsum(r)
    dd = float((eq - np.maximum.accumulate(np.maximum(eq, 0))).min())
    top = np.sort(r)[::-1]
    k = max(1, int(round(len(r) * 0.05)))
    return {"trades": len(r), "win%": 100 * (r > 0).mean(), "EV": r.mean(), "total_R": r.sum(), "max_DD": dd,
            "calmar": r.sum() / abs(dd) if dd else np.nan, "EV_ex_top5%": top[k:].mean(),
            "avg_win": r[r > 0].mean(), "avg_loss": r[r <= 0].mean()}


def report(d):
    from .entry_test_report import RED, labels
    from .mgmt_report import spy_ok
    spy = spy_ok()
    d = d.merge(labels(), on=["ticker", "flag_no"], how="left")
    d = d[(d.a1 == "OK") & d.hand.notna() & ~d.hand.isin(RED)].copy()
    d = d[d.a1_date.map(lambda x: spy.get(str(x)[:10], False))]
    lost = d.a1_R < 0
    unk = lost & ((d.get("same") == "DATA_SHORT") | (d.get("next") == "DATA_SHORT"))
    print(f"flags (FINAL view, attempt 1 traded): {len(d)} | attempt-1 losers: {int(lost.sum())} | "
          f"dropped for missing re-try data: {int(unk.sum())}")
    d = d[~unk]
    pen = lambda r: r - LOSS_EXTRA if r < 0 else r        # noqa: E731
    ok = lambda st, dt: st == "OK" and spy.get(str(dt)[:10], False)   # noqa: E731
    variants = {"A no re-try": [], "B next day+ (current)": [], "C same day, else next": [], "D same day only": []}
    re_ = {k: [] for k in variants}
    for r in d.itertuples():
        base = (r.a1_date, pen(r.a1_R))
        for k in variants:
            variants[k].append(base)
        if not r.a1_R < 0:
            continue
        s_ok = ok(getattr(r, "same", None), getattr(r, "same_date", None))
        n_ok = ok(getattr(r, "next", None), getattr(r, "next_date", None))
        s = (r.same_date, pen(r.same_R)) if s_ok else None
        n = (r.next_date, pen(r.next_R)) if n_ok else None
        # C: a same-day re-try that fills (and passes that day's SPY gate) IS the one re-try; otherwise the next-day rule.
        for k, t in (("B next day+ (current)", n), ("C same day, else next", s if s is not None else n), ("D same day only", s)):
            if t is not None:
                variants[k].append(t)
                re_[k].append(t[1])
    rows = []
    for k, v in variants.items():
        st = seq([x[1] for x in v], [str(x[0])[:10] for x in v])
        st.update(variant=k, retries=len(re_[k]), retry_EV=np.mean(re_[k]) if re_[k] else np.nan,
                  retry_win=100 * np.mean(np.array(re_[k]) > 0) if re_[k] else np.nan,
                  R_per_flag=st["total_R"] / len(d))
        rows.append(st)
    t = pd.DataFrame(rows).set_index("variant")
    cols = ["trades", "retries", "win%", "EV", "R_per_flag", "total_R", "max_DD", "calmar", "EV_ex_top5%", "avg_win",
            "avg_loss", "retry_EV", "retry_win"]
    pd.set_option("display.width", 250)
    print(t[cols].round(3).to_string())
    # timing detail on same-day re-tries
    sd = d[d.get("same").isin(["OK"])] if "same" in d else d.iloc[:0]
    if len(sd):
        print(f"\nsame-day re-tries that filled: {len(sd)}; same-day re-try R (raw) mean {sd.same_R.mean():.3f}, "
              f"win {100 * (sd.same_R > 0).mean():.1f}%; of those flags the next-day rule would have "
              f"re-entered {int(sd.get('next').eq('OK').sum())} (next-day R mean on the same flags "
              f"{sd[sd.get('next') == 'OK'].next_R.mean():.3f})")
        sd = sd.assign(y=sd.a1_date.astype(str).str[:4].astype(int))
        print("\nby era (same-day re-try raw R mean / count):")
        print(sd.groupby(pd.cut(sd.y, [2004, 2015, 2020, 2026], labels=["05-15", "16-20", "21-26"])).same_R.agg(["mean", "count"]).round(3).to_string())
    return t


def main():
    from .run_grid import _flags
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--report-only", action="store_true")
    a = ap.parse_args()
    p = os.path.join(config.OUTPUTS_DIR, f"sameday_retry{'' if os.environ.get('HTF_SAMPLE', 'dev') == 'dev' else '_' + os.environ['HTF_SAMPLE']}.parquet")
    if not a.report_only:
        flags = _flags(a.limit)
        from types import SimpleNamespace
        tasks = [(r.ticker, SimpleNamespace(**r._asdict())) for r in flags.itertuples()]
        tasks.sort(key=lambda x: -int(x[1].final_flag_end))
        print(f"{len(tasks)} flags")
        from tqdm import tqdm
        rows = []
        with ProcessPoolExecutor(max_workers=a.workers) as ex:
            futs = [ex.submit(_work, t) for t in tasks]
            for fu in tqdm(as_completed(futs), total=len(futs), desc="flags"):
                rows.append(fu.result())
        d = pd.DataFrame(rows)
        for c in d.columns:
            if d[c].dtype == object:
                d[c] = d[c].astype(str).where(d[c].notna(), None)
        d.to_parquet(p, index=False)
        print(f"saved {p}")
    d = pd.read_parquet(p)
    for c in ("a1_R", "same_R", "next_R"):
        if c in d:
            d[c] = pd.to_numeric(d[c], errors="coerce")
    report(d)


if __name__ == "__main__":
    main()
