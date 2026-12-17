# Taking this bot to real money

This is the write-up of the risk review of 2026-12-16 and of what was done
about it in the code.  It is deliberately explicit about what is **closed**
and what is **not**: three of the five P0 items are still open (P0-1, P0-2,
P0-5).  Of those three, one needs new measurement (P0-1), one needs a sample
that is big enough to act on (P0-2), and one is a separate engineering
project rather than a defect (P0-5).

Nothing in this document changes what the bot does.  The bot still only
alerts.  Two things were switched on on 2026-12-17, both by an explicit
decision and both measured first: the risk limits of P0-4 (they decide what
may be *advised*) and the depth capture of P0-1 (it writes its own file and
never touches an alert).

**Three of the five P0 items are still open** (P0-1, P0-2, P0-5);
`python -m k15m.readiness` says so and exits 1.

**None of the six P1 items is closed.**  Three of them were built on
2026-12-17 (P1-2 the rate limit, P1-5 the disk, P1-6 the identity of the
machine); the other three wait for a sample that is big enough, for the
Telegram token and for the official settlement of the live alerts.  See
section 4a.

---

## 1. The headline numbers, and where they come from

The P/L of this bot is only worth something if the *settlement* and the
*fee* are the ones Kalshi will apply to a real account.  Both are now
measured, and the numbers below are the fee-corrected result of Kalshi's own
settlement, not of the bot's own reading.

| sample | alerts | days | booked (gross) | official settlement | fee (direct) | net (direct) | ROI | fee (non-direct) | net (non-direct) | ROI |
|---|---|---|---|---|---|---|---|---|---|---|
| mac13 baseline | 86 | 2 entry days | +465c | **+165c** | 169.31c | **−4.31c** | −0.3% | 235.00c | **−70.00c** | −4.4% |
| mac13 2026-12-16 (live) | 51 | 1 day | +287c | **+287c** | 108.65c | **+178.35c** | 18.3% | 148.00c | **+139.00c** | 14.3% |

The two columns "booked" and "official settlement" are not the same thing:
the bot books a win or a loss from the price it read at the close, while the
reconciliation (`k15m/reconcile.py`) asks Kalshi what the contract actually
settled at.  On the baseline the two differ on 3 of the 86 rows, which is
where the 465c → 165c difference comes from.  On 2026-12-16 the two agree on
all 51 rows.

**Provenance of every number in the table.**  The "official settlement"
column is the `corrected_pnl_cents` column of the reconciliation sidecar
(`win-analysis/rec-baseline-tp.csv`, `win-analysis/rec-live-tp.csv`), joined
to the journal for the exit-leg price (the sidecar has no
`tp_target_cents`), and the fees are computed by `k15m/fees.py`.  The join is
by `(alert_ts_iso, ticker, setup, side)`.  The script that reproduces the
table is `win-analysis/check_official_fees.py` in the analysis workspace; it
prints exactly the numbers above.

**The sample is still too small.**  86 alerts over two entry days and 51
alerts over one day are below the gate of this project (30 closed alerts
*and* 3 trading days, see README 7.7).  The baseline row says: *after the
official fee, this sample did not pay for itself.*  The 2026-12-16 row says
the opposite.  Two samples of that size cannot be told apart - they are
consistent with a strategy that is break-even after fees, and equally with
one that is not.  Do not move a threshold on either of them.

### The "2026-12-16, 51 alerts" rule

The live sample is the rows of `win-analysis/mac13-live-20261217.csv` with
`alert_ts_iso <= 2026-12-16T23:33:31` - 51 rows, 38 take profits and 13
losses, cross-checked against `rec-live-tp.csv` (booked 287c, corrected 287c,
0 rows in disagreement).  It is **not** the "from 2026-12-16 10:30" set, which
books 208c.

One boundary detail matters when the set is reproduced with
`setup_stats`: the time window filter compares the *epoch* timestamp, and the
last row of the set has an epoch of `1797435211.0558221` - a fraction of a
second past the second that its ISO stamp shows.  A window of
`--until=2026-12-16T23:33:31` therefore drops that row and the sample
becomes 50 alerts / 87 legs; `--until=2026-12-16T23:33:32` reproduces the
51 alerts / 89 legs and the 108.65c / 148.00c fees of the table above.

---

## 2. A correction: the whole-cent reading of the price table

An earlier version of this review reported the fee of the baseline sample as
225c and of the live sample as 144c.  **Both numbers were wrong.**  They came
from reading the sparse official price table (pages 4 and 5 of the fee
schedule) as if every price between the listed points were priced at the
listed point above it.

The correction rests on three independent legs:

1. **The official formula.**  The fee schedule (page 2) gives
   `fees = round up(M x 0.07 x C x P x (1-P))` for the taker fee, and the
   rounding page defines "round up" as rounding the *fee + position cost* to a
   centicent.  Evaluated on the real legs of the sample this gives
   **235.00c** for the baseline and **148.00c** for the live sample - the
   same numbers as the official price table, but for every price and not only
   for the 42 listed ones.
2. **The official price table itself.**  All 42 listed points (21 prices x
   {1 contract, 100 contracts}) are reproduced point by point by
   `k15m/fees.py` - see `tests/test_fees.py`.
3. **A leg-level self-check.**  The misreading hits exactly the legs whose
   price is not a listed point.  In the baseline, 10 legs were priced at
   18-19c and read as 1c; that is the 10c difference (225c vs 235c).  In the
   live sample, 4 legs are affected, which is the 4c difference
   (144c vs 148c).  `win-analysis/check_band_delta.py` reproduces both.

The headline numbers of section 1 therefore are: baseline **−70c**
(non-direct) and **−4c** (direct), live sample **+139c** (non-direct) and
**+178c** (direct).  The earlier 225c/144c figures must not be used.

---

## 3. The fee model (`k15m/fees.py`)

The paper P/L of the journal is gross: one contract per alert, no fee, no
slippage.  On a 14c entry with a 12c take profit the official fee of the two
legs is about 2c - a sixth of the profit.  A strategy measured without the
fee is a different strategy, so the fee is part of the measurement now.

The model, in `Decimal` (a binary float cannot put a leg on the right side of
a grid boundary):

* the fee of a leg is `M x rate x C x P x (1-P)` with the taker rate 0.07 and
  the maker rate 0.0175, and the multiplier `M` of the series - the `KX*15M`
  series are not in the "Non-Standard Fees" table, so their maker multiplier
  is 0 and a resting take profit exit is **free**;
* the balance change is put on the user's grid - $0.0001 for a direct member,
  $0.01 for a non-direct member (FCM cleared) - and the fee is what is left of
  it: a **buy** costs `ceil_grid(cost + model_fee)`, a **sell** pays out
  `floor_grid(revenue - model_fee)`;
* a win or a loss has no exit leg: the contract is held to the expiry and
  there is no settlement fee (fee schedule, page 3).

The exit leg is a *sell* whether it is a taker (it lifts the offer) or a maker
(it rests on the book); `side` and `role` are orthogonal arguments of
`leg_fee_cents()`.

Measured over the sample (143 and 89 legs), a naive float implementation
overstates the total fee by 0.07c (rounding each leg up to the centicent) and
by 4.69c (rounding each leg to a whole cent).  Small numbers - but the
baseline sits at −4.31c, so a few cents decide whether a sample reads as
break-even or as a loss.

The measurement is available offline:

```powershell
# the plain report (unchanged, byte for byte)
.\.venv\Scripts\python.exe scripts\setup_stats.py logs\alerts.csv

# the same measurement with the official fee in it
.\.venv\Scripts\python.exe scripts\setup_stats.py logs\alerts.csv --fees
.\.venv\Scripts\python.exe scripts\setup_stats.py logs\alerts.csv --fees --fee-source observed
```

`--fees` appends a block at the *end* of the report; the plain report is
unchanged, so the two machines and the older runs stay comparable.  The
`observed` source prices the take profit exit at the ask the bot actually saw
instead of the target price of the alert.

---

## 4. The five P0 items

| # | P0 | Status | What exists | What is missing |
|---|---|---|---|---|
| P0-1 | The take profit is a *modelled* fill | **open** | `k15m/provenance.py` labels every row (`tp_target`, `tp_observed`, `settled`, `open`) and offers `verify_fill_against_depth()`; the label lands in the sidecar columns, **not** in the live journal's `notes` yet; `k15m/depth.py` reads the order book around every entry and every take profit and writes it to its own sidecar (`logs/depth.csv`, 22 columns, the journal keeps its 21) | the capture was **switched on on 2026-12-17** (`depth.enabled: true`) and the Windows bot runs it since 11:40, but the sidecar only holds the alerts that were fired after that - the take profit is still booked from the target price instead of from the book, and the alerts of the past have no depth at all |
| P0-2 | The settlement came from a different source than the bot | **open (the mechanism is in, the journal is not)** | `k15m/reconcile.py` compares every row against Kalshi's own result, the sidecar carries the official P/L and the fees, and `k15m/engine.py::_book_official` can book the official result into the journal (only `outcome`, `pnl_cents` and `notes` - the `settlement_price` column keeps the price the bot read itself; `scripts/claim_open_alerts_once.py` does the same offline and leaves a copy in `logs/backups/`), while `k15m/reclaim.py` re-adopts the alerts a restart left open | the live journals are still booked from the bot's own reading - the official settlement is a **sidecar**, not the journal - and the basis gap (0.16% median, 1.70% max) has not been measured on a sample that is big enough to act on.  A client for the official sources themselves (`k15m/official.py`, off by default, never run against a live feed) exists since 2026-12-17 |
| P0-3 | The fee eats the positive expectation | **closed in code, not in the strategy** | the fee model, the fee-aware report, the fee columns of the sidecar | the baseline sample is **negative** after the fee (−4c direct, −70c non-direct); the strategy's after-fee expectation is still unproven |
| P0-4 | No money and risk control | **closed in the configuration** | `k15m/risk.py`: per-trade cap, per-asset and total open exposure, daily loss circuit breaker, daily alert cap - all enforced *before* the alert is sent and before the journal row is written, and replayable over the journal | the values were decided on 2026-12-17 and written into `config.yaml` (40c / 40c / 100c / 150c / 100); they are **in-sample** (366 closed alerts over 6 trading days) and the bot still does not trade, so the limits only decide what may be advised |
| P0-5 | "Only alert" and "trade for real" are two different things | **open (engineering project, not a defect)** | the seam is written down: `k15m/readiness.py` lists the 10 requirements a real-trading bot has to meet | the whole path - orders, fills, positions, cancels, the money, the risk - does not exist, and this bot's read-only guard (`k15m/kalshi.py`) actively refuses it |

Nothing in this table may be read as "the bot is ready to trade".  P0-1 and
P0-5 are open, P0-2 is open because the journal itself is still
booked from the bot's reading, and P0-3 is only closed as far as the
*measurement* goes.

`python -m k15m.readiness` is the authority on this table and it is
deliberately more conservative than the code: it reports **3 P0 items open
(P0-1, P0-2, P0-5)** and exits 1.

### P0-1 in detail: the take profit is a model

A take profit in the journal is booked at exactly the target price of the
alert.  A real taker order would have been filled at whatever the book
offered, and a real maker order would only have been filled if somebody came
to it.  The recorder does not write the depth of the book
(`k15m/replay.py`), so there is nothing to check the fill against - not in
the journal, not in the 307 MB session recording.

What exists is the labelling: `k15m/provenance.py` classifies a row
(`FILL_MODEL_TP_TARGET`, `TP_OBSERVED`, `SETTLED`, `OPEN`) and provides
`verify_fill_against_depth(fill, depth, contracts)` for the day the depth is
recorded.  That label is produced on request and lands in the sidecar
columns - the live journal does not carry it yet.

### P0-1 in detail: the depth capture (built, switched on, filling up)

`k15m/depth.py` is the piece that was missing: it reads the book of the
market at the two moments that matter - the entry of an alert and its take
profit - and writes it to its own file.

* **The endpoint.**  `GET /trade-api/v2/markets/{ticker}/orderbook`, public,
  no key.  It answers with `orderbook_fp.yes_dollars` / `no_dollars`, each a
  list of `[price_dollars, count_fp]`, both sides **bids**, ascending, the
  best one last.  `count_fp` is a number of **contracts**
  ([order book responses](https://docs.kalshi.com/getting_started/orderbook_responses),
  [fixed point representation](https://docs.kalshi.com/getting_started/fixed_point_migration)),
  not a dollar amount.  The `KX*15M` books have a sub-cent tick
  (`tapered_deci_cent`), so the prices are kept in cents with two decimals:
  a book price of 45.2 ¢ is recorded as `45.20`, not as `45`.
* **The mapping.**  A book has no asks.  A YES ask of P is the NO bid of
  100−P, and the liquidity behind that ask is the size of the NO bid.  A long
  YES is therefore *exited* into the YES bid and *entered* from the YES ask
  (= NO bid).
* **The sidecar.**  `logs/depth.csv`, 22 columns, one row per sample.  The
  alert journal keeps its 21 columns - the depth is a sidecar, so every reader
  of the journal keeps working.  The last two columns say when the book was
  really read (`sampled_ts_iso`) and how far that was from the event
  (`sample_delay_s`): the lookup is a HTTP round trip, and a 15-minute crypto
  book can move a cent inside it, so the prices belong to the sampling
  moment and not to the moment of the alert.  A recorder refuses to write
  into a file whose header is from an older build - a row under a shorter
  header would be read in the wrong columns.  A live start moves such a file
  aside into `logs/archive/depth-through-<stamp>.csv` and begins a new one, so
  the capture keeps working after an upgrade and the old samples are kept.
* **The timing.**  The capture runs as a background task with a 5 s timeout,
  *after* the alert was sent and the journal row was written.  A timeout, a
  429 or a broken book means no sample; it never delays an alert and never
  costs a journal row.
* **The switch.**  `depth.enabled` in `config.yaml`, **off by default in the
  code**.  It was switched on on 2026-12-17 (`depth.enabled: true`,
  `depth.csv: logs/depth.csv`) and the Windows bot was restarted with it at
  11:40; the mac13 bot still runs the old configuration until it is
  deployed.  The sidecar only holds the alerts that were fired after the
  switch, and it only exists once the first alert has fired.
* **The read-back.**  `k15m.reconcile --depth-file logs/depth.csv` adds eight
  columns at the end of its output and sets `depth_verified` to `yes` only
  when the depth says the exit was fillable (`fillable` / `not_fillable` /
  `unknown`).
* **The matching.**  The capture runs *after* the alert was journalled, so the
  sample of an alert lies a little later than the alert itself.  The reader
  therefore looks **forward**: the entry sample is the first entry sample of
  that ticker at or after the alert (within 60 seconds), the exit sample the
  first exit sample at or after that entry sample (within 2 hours, and never
  past the expiry of the contract that the row says the position had).  A
  ticker that is alerted twice has two entries and two exits, and each alert
  gets its own pair.  When there is no sample in the window the answer is "no
  depth" - the book of an earlier alert is never borrowed.  A contract that
  was settled at the expiry has no exit sample at all: it was never sold into
  a book.
* **The guard.**  `GET /markets/{ticker}/orderbook` is the one path the
  read-only guard lets through; orders, portfolio, cancels and everything else
  are still refused, and the tests check it.
* **The probe.**  `scripts/probe_depth.py` reads the book of an open market
  and writes one sample in the format of the sidecar, without starting the
  bot and without writing to the journal.

What this does **not** do: it does not change how a take profit is booked (it
is still booked at the target price), it does not reach the alerts of the
past, and it does not close P0-1.

### P0-4 in detail: the risk limits and the numbers they were given

`k15m/risk.py` reads the `risk` section of `config.yaml`:

| key | meaning | value (2026-12-17) | what the sample says |
|---|---|---|---|
| `max_trade_cents` | the biggest stake one alert may risk | **40c** | the biggest entry of the sample was 40c, so it blocked nothing (35c would have blocked 19 alerts, 30c 49) |
| `max_open_exposure_cents` | the biggest open exposure per asset (the rule the engine already had) | **40c** | 30c, 40c and 60c all blocked nothing; 20c would have blocked 2 alerts |
| `max_total_exposure_cents` | the biggest open exposure over all assets | **100c** | the peak of the sample was 88c, so it blocked nothing (80c would have blocked 2) |
| `max_daily_loss_cents` | the daily circuit breaker: at or below −Xc of realized P/L no further alert is advised | **150c** | blocked 47 alerts whose own P/L was −71c and narrowed the worst day from −241c to −170c |
| `max_daily_alerts` | the biggest number of alerts of one day | **100** | the busiest day had 91, so it blocked nothing; a cap of 80 would have blocked 17 alerts that went on to win +175c |
| `contracts_per_alert` | how many contracts one alert stakes | 1 | the paper model of the bot |

A missing key and a zero still mean the same thing: the limit is off.  These
five numbers were measured on the recorded journal - 366 closed alerts over
6 trading days (2026-12-12 … 2026-12-17) - before they were written down.

**They are in-sample numbers.**  They describe those six days; they are not
a claim about the next one.  The sample clears the bar of a threshold change
(30 closed alerts and 3 trading days), but six days of one kind of market is
not a regime.

**The day still ends below −150c.**  The breaker trips when the realized P/L
of the day is at or below −150c, and the alert that trips it is still open
and can lose more - the worst single trade of the sample was −37c.  That is
where the −170c of 2026-12-13 comes from, and it is why the numbers above
cannot be read as "the loss of a day is never worse than the limit".

**What the limits cost on the sample.**  Replaying the whole journal with
the shipped configuration:

```powershell
.\.venv\Scripts\python.exe -m k15m.risk --logbook logs\alerts.csv --config config.yaml
```

gives 366 alerts, 319 advised, **47 blocked - all of them by the daily
breaker, all of them on 2026-12-13**, and not one alert blocked by the size
limits.  The three size limits are insurance, not a brake: on this sample
they never had to fire.

The realized P/L of a day is booked on the **day of the alert**, not the day
of the settlement: the journal has no close timestamp, and after a restart
the day of the alert is the only one that is still known.  The live path and
the seeded path (after a restart) agree on that rule.

The **offline replay** (`k15m/risk.py --logbook`) books it on the same day.
It used to book it at the close, which moved an alert of 23:59 into the next
day: the daily distribution of the replay then disagreed with the journal it
replays, and the daily loss limit would have tripped on a day the bot never
lost money on.  The replay now agrees with the bot - the per-day P/L of the
replay and of the journal are the same numbers (2026-12-12 … 2026-12-17:
−59c, −241c, +83c, +325c, +507c, +137c).

The limits can be replayed over the journal without touching a bot:

```powershell
.\.venv\Scripts\python.exe -m k15m.risk --logbook logs\alerts.csv --config config.yaml
```

### P0-5 in detail: the seam

Turning this bot into a trading bot is not a bug fix, it is a new program:
it needs order placement and cancellation, fill reporting, a position book,
the money, and the risk control that sits on top of it.  This repository
deliberately does not have those paths, and `k15m/kalshi.py` refuses them
(`_assert_read_only`) so that a mistake cannot turn an alert into a trade.

`k15m/readiness.py` is the checklist of what would have to exist:

```powershell
.\.venv\Scripts\python.exe -m k15m.readiness
```

It exits 1 while any P0 item is open - it is a gate, not a report.

---

## 4a. The six P1 items

None of the six P1 items is closed.  Three of them were worked on
2026-12-17 (P1-2, P1-5, P1-6), and the other three are waiting for data or
for a secret that only the user can supply.

| item | state | what was done | what is missing |
|---|---|---|---|
| P1-1 sample size | open | the gate is in the code: `k15m/setup_stats.py` refuses to talk about a threshold below 30 closed alerts and 3 trading days ("too small - do not tune"). The journal holds 366 closed alerts over 6 days. | the 27 alerts of the live Windows bot are still not reconciled against the official settlement, and the formal 3-day window comparison runs with the scheduled job of 2026-12-19 10:30 |
| P1-2 latency / rate limit | **built** | a rate limited read waits and asks again: the `Retry-After` of the server is honoured (seconds and HTTP date), the wait grows exponentially when the server says nothing, one wait is never longer than 20 s and the total waiting time of one request never passes 45 s (`k15m/kalshi.py`). | the websocket still needs an API key to authenticate, and that key is the user's to add - it was not asked for and never printed |
| P1-3 observability | open (with a documented deviation) | the settlement source of every row is known: `k15m/report.py` and `k15m/setup_stats.py` bucket the rows by it, and the provenance and reconciliation sidecars carry it as a column. | the journal keeps its 21 columns, so the settlement source lives in the sidecars and not in `logs/alerts.csv` - a deliberate deviation from the checklist.  The Telegram token is still missing, so the alerts only reach the local log |
| P1-4 unstable take profit rule | open | `setup_stats` reports what the alerts would have done **without** the take profit (`expiry_wins`), next to the take profit result. | the sample is still too small to decide the rule; the 30 alerts / 3 days gate applies here as well |
| P1-5 resources and disk | **built (Windows)** | the log file was already rotated; now the raw recording is rotated by size as well (`k15m/replay.py`, 64 MB by default).  The newest three segments are kept next to the live file and the replay reads them together with it, in the order they were written - older segments are deleted. | the `bot.stderr.log` of the mac13 box is written by launchd, not by the bot - that one is a job of the launchd definition, and the mac13 box was not touched |
| P1-6 two machines, one signal | **partly built** | every alert and every journal row now carries the identity of the machine it came from (`k15m/node.py`), and a machine may be told to stay quiet (`node.alert_enabled: false`) so the second box does not double every signal. | the name is written into the notes column, because the journal format may not grow; a real cross-machine de-duplication would need a shared state, which does not exist yet |

The identity of the machine is **not** written into `config.yaml`: both
machines read the same file, so an identity written down in it would give
both the same name.  The environment variable `K15M_NODE_ID` names a
machine; without it the hostname is used.

---

## 4b. The two P2 items

Neither of the two P2 items is closed.  P2-1 was worked on on 2026-12-17; P2-2
needs the secrets of the account, which are the user's to add.

| item | state | what was done | what is missing |
|---|---|---|---|
| P2-1 the exchange rules of a 15-minute contract | **partly built** | the rules are written down in `k15m/settlement.py` (pure functions, no network): the official reference price (crypto: the CF Benchmarks RTI = the mean of the sixty one-second prices of the last minute; metals: the close of the one-minute Pyth metal index candle), the close guard (`settlement.min_minutes_left`), the warning that an exit order close to the expiry can be rejected (`MARKET_INACTIVE`), the delay of the settlement (measured on 2026-12-17: close + 7 s for the crypto series, close + 22 s for the metal series) and the alignment of `alert_window_s` with the contract quarters.  The optional booking of Kalshi's own result (`settlement.use_official_result`) waits for the finalized market instead of the bot's reading - **off by default**. | the raw RTI is served by Kalshi (the `cfbenchmarks_value` channel and the REST passthrough) and the official metal index by the paid Pyth feed - a client for both exists (`k15m/official.py`) but is **off by default and was never run against a live feed**, so the basis gap of 0.36 % - 1.70 % is not removed here yet.  The switch is off, so the journal is still booked from the bot's own reading: **P0-2 stays open**, and the 100 % official reconciliation of the baseline (86 alerts) and of 2026-12-16 (51 alerts) is still missing |
| P2-2 keys and dependencies | open | the secrets are not in the repository (`.env` and `logs/` are gitignored) and they were never printed.  The client refuses every trading endpoint on purpose (`_assert_read_only`). | the scope of the API key, the stability of the proxy chain and the question of a separate demo key are the user's to answer - the key was never requested from him.  The websocket still runs without the key (`require_auth: false`), so the bot polls over REST |
| P2-2 the official reference sources (added 2026-12-17) | **client built, off by default** | `k15m/official.py` reads the three sources Kalshi serves: the CF Benchmarks websocket (`cfbenchmarks_value`), the CF Benchmarks REST passthrough (`GET /trade-api/v2/cfbenchmarks/values?id=BRTI`, 50 read tokens per request, entitlement needed) and the Pyth websocket (`pyth_value`, paid).  The transport is chosen **per asset** (crypto → CF, metals → Pyth, an unknown series → none); the CF field `last_60s_windowed_average_15min` is labelled as the settlement basis, the trailing mean and every Pyth tick as observations only; the REST parser recognizes the known shapes and gives up on anything else instead of guessing a number; the reading travels into the notes of the journal as text, so the journal keeps its 21 columns, and it decides nothing.  With `official.enabled: false` (the shipped config) the client makes no call at all. | the three doors: the **Kalshi API key of the account**, an **entitlement for the CF passthrough** and the **paid Pyth feed** ($1,000 a month, the first seven days free) - all of them the user's to open.  Nothing about the client is proven in production: it has never read a live message.  **P0-2 is not closed by the client alone** |

Two honest notes about P2-1, so that nothing is over-claimed:

* the close guard with the shipped value of 2 minutes **cuts nothing today**:
  the dip setup already requires 4 minutes left.  A test freezes this down, so
  the number cannot quietly become a claim that a filter is at work;
* the official settlement of a live alert is a *mechanism*, not a proof: it
  books what Kalshi decided, but the basis gap of the *price source* stays
  where it is, and nothing about it is verified against the 137 alerts of the
  two samples that exist.

---

## 5. What is not proven

* the after-fee expectation of the setups (P0-3, sample too small),
* whether a take profit would have been filled (P0-1, the depth capture runs
  on the Windows bot since 2026-12-17 11:40, but the sidecar only holds the
  alerts of that run and the take profit is still booked from the target
  price),
* the risk limits outside the sample they were measured on (P0-4, the
  values are in-sample and the bot does not trade anyway),
* the settlement of the live Windows bot (27 alerts, no official
  reconciliation yet),
* the behaviour of the fee models for a member account that is not a direct
  member and not FCM cleared (the fee schedule covers the general case and
  the listed non-standard series; a different clearing arrangement has to be
  checked against the fee schedule of the account itself),
* the settlement basis of the live alerts (P2-1: the bot can read what Kalshi
  settled a contract against, and a client for the official sources exists -
  the CF Benchmarks REST passthrough and websocket, the Pyth websocket - but it
  is off by default and was never run against a live feed, so the basis gap of
  0.36 % - 1.70 % is still there).

---

## 6. How to reproduce every number of this document

```powershell
# the fee-corrected official P/L of both samples
.\.venv\Scripts\python.exe ..\win-analysis\check_official_fees.py

# the whole-cent correction (225c vs 235c, 144c vs 148c)
.\.venv\Scripts\python.exe ..\win-analysis\check_band_delta.py

# the float vs Decimal difference (0.07c / 4.69c)
.\.venv\Scripts\python.exe ..\win-analysis\check_float_delta.py

# the fee-aware report of a journal
.\.venv\Scripts\python.exe scripts\setup_stats.py logs\alerts.csv --fees

# the readiness gate
.\.venv\Scripts\python.exe -m k15m.readiness

# a live order book, read with the new client and written with the recorder
$env:KALSHI_PROXY="http://127.0.0.1:1080"   # only needed on a blocked network
.\.venv\Scripts\python.exe scripts\probe_depth.py
```

## 7. The rules of the rollout

* every new capability is default-off until a value is authorized and written
  into `config.yaml`;
* the live bots are not restarted and `config.yaml` is not edited without
  the explicit go of the owner of the machines;
* the 2026-12-19 10:30 comparison run (baseline vs. live, three windows,
  two accounts) is the first point at which anything is deployed;
* no order is ever placed by this tool: `k15m/kalshi.py` refuses the trading
  endpoints, and the tests check that it does.
