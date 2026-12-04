# HTF VPS bot: build spec (`htf_long_daily.py`)

For: Cursor on the VPS, building the HTF bot as a clone of the **current** `ep_long_daily.py` that already runs there.
Read with `HTF_Strategy_FINAL.md` (the trading rules and why). Where they differ, this file wins: it records
decisions made after FINAL was locked (no 15-session window, armed-only sheet, shared account).

Written 2026-12-03.

---

## 1. What to build, in one paragraph

A new script `htf_long_daily.py`, in the same folder as `ep_long_daily.py`, that reuses EP's plumbing:
- the DAS CMD API connection and reconnect logic;
- the Google Sheets client and the "rebuild a tab from state" writer;
- Discord notifications (`notify_discord.py`);
- the state file, the scheduler loop and the startup reconcile.

What's new is the logic. Each morning it reads the armed flags from the **HIGH TIGHT FLAGS ENTRY** sheet. From 10:00 ET
it buys a flag when price breaks max(R1, the 30-minute opening high) + $0.01. Open positions are managed with:
- a 0.75 × ADR stop;
- a 5-step sell ladder;
- breakeven after the first sale;
- an exit on the first touch of the 20-day SMA.

**Do not modify EP's trading logic.** The only EP change allowed is the small reconcile patch in §8.

## 2. Config (env vars / constants at the top)

| Name | Value | Note |
|---|---|---|
| `HTF_SHEET_ID` | `1Yz-ihk_9sqIMx-eryIKcvIPpRVNfcSLyhL6E8Mh8xOk` | Sheet "HIGH TIGHT FLAGS ENTRY" |
| `SHEET_CREDENTIALS_FILE` | EP's `credentials.json` | Same service account; it already has edit access |
| `ACCOUNT_SIZE` | 34000 | Used only for sizing |
| `RISK_PCT` | 0.25 | % of `ACCOUNT_SIZE` risked per trade (entry − stop). 34000 × 0.25% = $85 |
| `STOP_ADR_MULT` | 0.75 | |
| `LADDER` | +20%, +27.5%, +35%, +42.5%, +50% | 10% of the ORIGINAL shares at each |
| `SMA_EXIT_LEN` | 20 | |
| `ENTRY_ARM_TIME` | 10:00:00 ET | 30-minute opening range = 09:30:00–09:59:59 |
| `SHEET_READ_TIME` | 09:29:30 ET | One read per day, like EP |
| `NEAR_TRIGGER_PCT` | 1.0 | Send the buy-stop once last price ≥ trigger × (1 − 1%) |
| `REENTRY_MAX_SESSIONS` | 10 | Re-try window after a losing stop-out (§6) |
| `MIN_FREE_BP` | 0 | Skip a new entry if DAS buying power − order cost < this. Raise it to keep room for EP |
| `ROUTE` | same as EP (SMAT) | |
| `DISCORD_WEBHOOK` | EP's, or a new HTF channel | Prefix every HTF message with `[HTF]` |

**There is no cap on the number of positions.** Buying power is the only limit (user decision).

## 3. The Google Sheet

Four tabs. Row 1 = headers. A "How this tab works" note column sits to the right of each tab's data.
**Never write past the last data column** of a tab.

### 3a. `Entry Sheet` (INPUT, read once at 09:29:30; never write to it)

Columns A–J, exactly: `Ticker | R1 | Pattern | Armed On | ADR14 % | Prior Close | SPY Gate | Enabled | Flag ID | Uploaded At`

| Column | Type | Use |
|---|---|---|
| Ticker | str | |
| R1 | float | The flag's resistance line (high of the R1 candle) |
| Pattern | str | Green HTF / Perfect HTF / Big Green Flag / Big Perfect Flag. Only these four are ever uploaded |
| Armed On | yyyy-mm-dd | Logging only |
| ADR14 % | float (e.g. 5.28 = 5.28%) | Fallback only; the bot computes ADR14 itself (§5) |
| Prior Close | float | Fallback / sanity check |
| SPY Gate | OK / BLOCKED / UNKNOWN | Fallback only; the bot computes the gate itself (§4) |
| Enabled | "TRUE" / "FALSE" (string) | FALSE = skip the row today |
| Flag ID | str, e.g. `CGON-2026-11-24-132704` | **The flag's identity.** Key every piece of state and History row on it |
| Uploaded At | "yyyy-mm-dd HH:MM" | If the newest is older than today 00:00 ET, Discord-warn "Entry Sheet not uploaded today" and still use it |

The user's screener rewrites rows 2+ every morning with **armed flags only**: touched, hand-disarmed and red flags never
appear. A flag disappears from the sheet the day after it touches R1, so the bot must keep its own state for any flag
it has traded (needed for the re-try, §6).

**Row validation**, logged and skipped, never crash:
- ticker empty;
- R1 ≤ 0;
- Enabled ≠ TRUE;
- duplicate ticker (keep the first);
- ticker currently held by HTF;
- ticker currently held by EP (§8);
- Flag ID already traded (unless it's eligible for its re-try, §6).

### 3b. `Current Watch List` (OUTPUT)

Columns A–K: `Ticker | Flag ID | Pattern | Armed On | R1 | 30m High | Trigger Price | Shares | Stop Price | Try # | Status`

Status values:
- `Waiting`: before 10:00, or not near the trigger yet;
- `Order Sent`: the buy-stop is live at DAS;
- `Filled`;
- `SPY Blocked`;
- `Skipped: <reason>`: BP, no data, EP holds it, etc.

Rebuild the tab from state:
- after the 09:29:30 read;
- at 10:00;
- on every status change, throttled to at most 1 write per 30 s;
- at the close.

### 3c. `Current Positions` (OUTPUT, same idea as EP's tab)

Columns A–X:
`Ticker | Flag ID | Pattern | Try # | Entry Date | Entry Price | Shares (Orig) | Original Position Size ($) | R Risk Amount ($) |
Shares Remaining | Shares Remaining % | Current Position Size ($) | Core Shares (Riding 20D SMA) | Stop Price | Stop Status |
Target +20% | Target +27.5% | Target +35% | Target +42.5% | Target +50% | Last Close | 20D SMA | Dist. to 20D SMA % | Unrealized %`

- **Stop Status:** `Initial` / `Breakeven` / `20D SMA`, whichever is setting the current stop level (§5).
- **Target cells:** the price, or `SOLD mm-dd` once that partial has filled.

### 3d. `History` (OUTPUT, one row per trade, for life)

Columns A–N:
`Entry Date | Ticker | Flag ID | Pattern | Try # | R1 | ADR14 % | Entry Price | Shares (Orig) | R Risk Amount ($) | Exit Date | Exit Reason | Realized P&L ($) | Realized R`

- Append the row the moment an entry fills.
- Fill in the Exit columns in place when the trade fully closes.
- **Exit Reason:** `Stopped Out` / `Breakeven Stop` / `20D SMA Exit` / `Manual`.
- **Realized R:** total P&L, partials included, ÷ R Risk Amount.

## 4. Daily timeline (ET, trading days only; skip holidays like EP does)

| Time | Action |
|---|---|
| Startup | Load state; reconcile against DAS (§8); re-place any missing protective stops; Discord "HTF bot up: N positions, M flags in state". |
| Before 09:29:30 | Pull DAS daily bars for SPY and for every held ticker. Compute the **SPY gate** = SPY's prior close > SMA200 of the 200 closes ending at the prior close. Compute each position's stop level for today (§5); replace its resting stop if it changed. |
| 09:29:30 | Read the Entry Sheet once (§3a). Build today's watch list = valid sheet rows + flags in state eligible for a re-try (§6). Pull daily bars and compute ADR14 for each (§5). SPY gate False: every watch row = `SPY Blocked`; no entries today. Positions are still managed. |
| 09:30–10:00 | Track each watched ticker's opening-range high (highest trade 09:30:00–09:59:59, regular session only; DAS minute bars or Lv1/T&S). |
| 10:00 | Per watch row: `trigger = round(max(R1, OR_high) + 0.01, 2)`. Compute the stop and shares at the trigger (§5). |
| 10:00–15:59 | Watch quotes. When last ≥ trigger × (1 − `NEAR_TRIGGER_PCT`%), check BP (§7), then send a **buy-stop** (STOPMKT, DAY) at the trigger for `shares`. On fill, at once: place the protective stop (§5) and the 5 GTC limit sells (§5), add the position to state, append History, Discord. |
| 15:59–16:00 | Cancel every unfilled HTF entry order (DAY orders expire anyway; cancel explicitly and log). |
| After close | Rebuild Watch List (final statuses), Positions and History. Save state. |

**Gap over R1:** nothing special. The 30-minute high is already ≥ the open, so the trigger is the 30-minute high. Never buy
at the open.

**Price above the trigger at 10:00:** can't happen with a real 30-minute high (the high includes every trade up to
10:00). If data is missing and it does, skip the row (`Skipped: no OR data`). Never chase.

## 5. Position math (must match the backtest exactly)

**ADR14** (the backtest's `adr14()`): use the 15 completed daily bars before today. Over the last 14 of them:
`ADR14 = (mean(high) − mean(low)) / close_of_the_most_recent_completed_day`. Fewer than 15 bars: use the sheet's ADR14 %
÷ 100 if it's there; else skip the row.

**At 10:00, per watch row:**
- `stop_at_trigger = trigger × (1 − 0.75 × ADR14)`
- `risk_per_share = trigger − stop_at_trigger`
- `shares = floor(ACCOUNT_SIZE × RISK_PCT / 100 / risk_per_share)`. Skip if shares < 1.

**On fill, at price F:**
- **Initial stop** = `round(F × (1 − 0.75 × ADR14), 2)`. Re-base on the real fill, not the trigger. R = (F − initial stop) × shares.
- **Ladder:** 5 GTC limit sells, each = `round(0.10 × shares_orig)` shares (the last one gets any rounding remainder
  ≥ 1), at F × 1.20, 1.275, 1.35, 1.425 and 1.50. A gap through several levels fills them at the open; that's correct.
- **Core:** whatever remains after the ladder (≥ 50%) is only sold by the stop below. There are no more targets.

**Stop level, one resting STOP order for ALL remaining shares.** This is how the backtest's `20ma_touch` works: the
level is yesterday's finalized 20-day SMA, floored, and an intraday touch exits.
- `floor = initial_stop` until the first ladder sale fills, then `floor = F`. That's breakeven, and it never goes back down.
- Each morning before 09:30: `level = max(SMA20_of_the_20_closes_ending_yesterday, floor)`. Also apply it on the fill
  day itself, using yesterday's SMA20.
- Replace the stop order if the level changed. The level may go DOWN if the SMA falls, but never below `floor`.
- After each ladder fill: set the floor to F if it isn't already, and reduce the stop order's quantity to the shares remaining.
- **Edge case:** if `SMA20 ≥ F` at the moment of the fill, use the floor alone until SMA20 first drops below F. The
  backtest dropped these trades; this fallback is the safe live version.

**Exit reason:**
- level == initial stop and no ladder fill yet → `Stopped Out`;
- level == F → `Breakeven Stop`;
- otherwise → `20D SMA Exit`.

**Earnings:** hold through them. No special handling.

## 6. Re-try (one per flag)

- **Eligible** if the flag's first trade (Try 1) exited `Stopped Out`, i.e. a loss before any partial.
- **When (decided 2026-12-04, findings §42):**
  - **Same day first:** right after the losing exit, re-arm the SAME session's trigger, i.e. that day's 30-min high
    (max(R1, OR high) + $0.01). If price breaks it again after the exit (and after 10:00), that fill is the re-try.
    Exits before 10:00 (a gap-down stop at the open) wait for 10:00 and use that day's 30-min high like any session.
  - **Else the following sessions:** if it doesn't fill that day, cancel at the close as usual. It's re-armed each
    session through exit + `REENTRY_MAX_SESSIONS` (10) sessions, with each session's fresh 30-min high.
- **Same entry rule:** fresh ADR14, fresh stop and shares (computed from the re-try trigger), and the SPY gate for that
  session must be OK.
- **Buying power:** the stopped-out shares freed their buying power, so the same-day re-try goes through the normal §7 check.
- The flag is usually gone from the sheet by then, so take R1 / Pattern / Flag ID from state. If the user puts it back
  on the sheet with a NEW R1, that's a new flag (new Flag ID), so treat it as a fresh Try 1.
- Try 2 never gets another re-try. Drop the flag from state when the window ends or Try 2 closes.

## 7. Buying power

- Unfilled flags use **no** buying power: an order goes to DAS only when price is within 1% of the trigger. On a normal
  day only a few orders are live at once.
- Before sending each entry order: query DAS buying power (whatever EP uses). If `BP − shares × trigger < MIN_FREE_BP`,
  don't send; status `Skipped: BP`, and Discord once per ticker per day.
- Rough sizes at $34k / 0.25%: a position is ~$1.0k–3.3k (median ~$2.3k). Ten open ≈ $23k. All 37 of today's armed flags
  filling at once ≈ $88k, more than overnight BP, so the BP check matters on hot days.

## 8. Shared DAS account with EP (user decision)

Both bots trade the same account, so each must ignore the other's positions:
- HTF keeps its own state file, `state/htf_state.json`: positions, open order ids, traded Flag IDs, re-try eligibility.
  **Never touch EP's state file.**
- **HTF startup reconcile:** only compare DAS positions for tickers in HTF state. A DAS position that isn't in HTF state
  belongs to EP or to the user, so ignore it; don't alert and don't close it.
- **EP patch (the only EP change):** in EP's `reconcile_on_startup`, and anywhere EP treats unknown positions or orders
  as "untracked", skip any ticker listed in `state/htf_state.json` → `positions`. Read the file if it exists; ignore it
  if it doesn't.
- **Same ticker in both systems:** HTF skips the entry (`Skipped: EP holds it`). If HTF holds a ticker, EP's own
  watch-list logic decides; flag it in Discord.
- **Order cancels:** only cancel order ids HTF placed (saved in state). Never "cancel all".
- Mark HTF orders in DAS if the CMD API allows a token / notes field; otherwise rely on the saved order ids.

**Process layout (decided 2026-12-03):** HTF runs as its OWN Python process with its OWN Windows Task Scheduler entry,
and its own DAS CMD API socket connection on the same host and port as EP. The CMD API manual's `CLIENT` command
("returns connected client numbers") implies multiple simultaneous clients.
- **Before building, verify** with EP running: open a second socket to the CMD API, `LOGIN`, send `CLIENT`. Expect 2.
  If the second connection is refused or kicks EP off, stop and tell the user. The fallback is merging HTF into EP's process.
- **Each connection likely receives `%ORDER` / `%POS` / `%TRADE` updates for the WHOLE account,** EP's included. HTF
  must act only on events for its own order ids, or its own Token if NEWORDER's Token field is used (the manual added
  a Token to `%OrderAct` on 2023-11-15). EP must likewise ignore HTF's orders. Stamp every HTF order with a Token
  prefix such as `HTF` if supported.
- Each connection has its own Lv1 / T&S / chart limits. HTF watches at most ~40–60 tickers, so stay under them.

## 9. Failure handling

- **Sheet read fails at 09:29:30:** retry every 30 s until 09:59. Still failing: no new entries today; Discord alert. Positions are unaffected.
- **DAS disconnect:** reuse EP's reconnect. After reconnect, re-check every position's stop and ladder orders exist; re-place any that are missing.
- **Bot restart mid-day:** rebuild today's watch list from state. Don't re-read the sheet after 09:59, and never re-send an entry that already filled.
- **Every skip and error:** one log line, plus Discord for anything that needs a human.

## 10. Test plan before going live

1. **Dry-run mode** (`--dry-run`): everything runs, but orders are logged instead of sent. Run it for 2–3 sessions and
   compare the logged trigger, stop and shares against the screener's numbers for the same flags.
2. **Paper / tiny live:** `RISK_PCT = 0.05` for the first week if DAS has no paper mode.
3. **Check:**
   - EP's next startup doesn't flag HTF positions;
   - the stop order quantity drops after each partial;
   - the stop moves to F after the first partial;
   - the SMA20 stop updates each morning.

## 11. Files on the VPS when done

| File | Status |
|---|---|
| `htf_long_daily.py` | new |
| `state/htf_state.json` | created on first run |
| `ep_long_daily.py` | existing, plus the §8 reconcile patch |
| `notify_discord.py` | existing, reused |
| `credentials.json` | existing, reused |
| `.env` | add `HTF_SHEET_ID` (and an HTF Discord webhook if wanted) |
| `README_HTF.md` | new: how to start / stop it, the schedule, and what each Discord alert means |
