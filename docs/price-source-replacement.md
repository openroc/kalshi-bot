# Replacing the Pyth feed with public market feeds

Written 2026-12-20, rewritten the same day after the live run, and extended
the same evening with the replay comparison, the measured cost of the
quiet-market gate and the recomputed journal counts. Every number in this
document was measured on that day; nothing here is a projection.

## What this is, and what it is not

The bot reads its **crypto** prices from a public market feed (the Kraken
websocket) instead of from Pyth. That is a replacement of the *price feed*,
on the crypto series only.

It is **not**:

- a replacement of the settlement basis. Kalshi settles the crypto series
  on the CF Benchmarks index (the mean of the sixty one-second values of
  the last minute of the contract). The websocket ticker is a different
  (but very close) number - see the measurement below.
- a replacement of the Pyth metal indices. The metals are deliberately
  **not** in the overlay; the reasons are measured and written down in
  "The metals" below.
- a profitability claim. No threshold was changed and no statistical
  statement is made.

The alternative feeds are read-only: public market websockets and public
REST endpoints. No order endpoint is touched, and `k15m/kalshi.py` was not
modified at all (`_assert_read_only` and `FORBIDDEN_PATH_FRAGMENTS` are
untouched - the file does not appear in the diff).

## Why the Pyth feed was not usable here

Measured 2026-12-20 from both machines:

| Channel | Result |
|---|---|
| Pyth Lazer websocket (all three exit URLs) | HTTP 429 on every connection |
| Pyth Hermes REST (`/v2/price_feeds`) | HTTP 403 `Not entitled` for all nine feeds |
| `data-api.pyth.network` | decommissioned |
| Kalshi's own CF/Pyth reference channel | needs signed headers; `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY` are empty (length 0) on both machines |
| Pyth index / metal feeds | need the paid "pyth-indices" entitlement |

So the feed could not be paid for, and the free keys were refused.

## How the source was chosen: measure the basis first

Kalshi's **public** markets payload carries the settlement value, so the
basis can be checked without any key at all:

- `expiration_value` - the value the contract actually settled on.
- `floor_strike` - the previous quarter's settlement value, i.e. this
  quarter's strike.
- `rules_primary` - the rule text, which names the basis (for
  `KXBTC15M-26DEC191900-00`: CF Benchmarks BRTI, sixty-second mean;
  close 2026-12-20T00:00:00Z, basis 47044.47, floor_strike 47093.43).

The probe (`win-analysis/basis_probe.py`) took the one-minute candles of
each candidate source inside the settlement minute of every settled contract
and compared them with `expiration_value`. Deviation is reported in basis
points (bps). It compares the mean of the four prices of the candle
(open, high, low, close) with the settlement value.

### Seven crypto series x 40 settled contracts each (280 contracts)

The mean deviation of the source from the settlement basis, per series
(`basis-crypto4-20261220.json`):

| Series | Kraken (USD) | Coinbase (USD) |
|---|---|---|
| BTC | **+0.43 bps** | +8.06 bps |
| ETH | **−0.03 bps** | +10.72 bps |
| XRP | **−1.43 bps** | +13.98 bps |
| SOL | **−0.44 bps** | +14.52 bps |
| DOGE | **−2.46 bps** | +17.06 bps |
| BNB | **−6.28 bps** | +10.25 bps |
| HYPE | **−1.85 bps** | −3.30 bps |

A source quoted in USDT (bybit, okx, binance) sits about +4 to +5 bps above
the basis - the USDT/USD basis, a constant offset that is small but not
nothing next to the 12-15 bps the setups move.

### Why Coinbase looks so much worse: it does not trade

A candle whose open, high, low and close are all the same is a minute in
which the venue did not trade at all - it quotes the price of the last
trade, which by then can be far from the settlement basis. Counting those
flat minutes per series (`basis-crypto4-20261220.json`):

| Series | Coinbase: flat minutes / 40 | deviation on the flat minutes | Kraken: flat minutes / 40 | deviation on the flat minutes |
|---|---|---|---|---|
| BTC | 8 | +35.5 bps | 0 | - |
| ETH | 8 | +52.7 bps | 0 | - |
| XRP | 10 | +66.8 bps | 0 | - |
| SOL | 10 | +63.2 bps | 0 | - |
| DOGE | 23 | +39.0 bps | 16 | +3.8 bps |
| BNB | 26 | +26.8 bps | 22 | +6.6 bps |
| HYPE | 13 | +15.6 bps | 12 | +3.9 bps |

Both venues are quiet on the thin pairs, but Kraken's old price is still
within a few basis points of the settlement basis, while Coinbase's is not.
That is the reason the configuration uses Kraken for all seven series.

### The second half of the problem: a quiet market is not a dead feed

The first live run of the Kraken feed paused the alerts of three assets:

```
08:48:28 Health alert - BNB 15M feed problem: no price update for 90s.
08:50:58 Health alert - DOGE 15M feed problem: no price update for 90s.
08:54:11 Health alert - HYPE 15M feed problem: no price update for 91s.
```

The Kraken ticker only pushes a message **when a pair trades**. Measured
over 180 seconds (`win-analysis/kraken_doge.py`):

| Pair | messages | median gap | max gap |
|---|---|---|---|
| DOGE/USD | 5 | 22.9 s | 119.1 s |
| BNB/USD | 4 | 30.8 s | 81.7 s |
| HYPE/USD | 16 | 7.2 s | 33.8 s |
| SOL/USD | 36 | 2.1 s | 31.0 s |
| XRP/USD | 16 | 7.2 s | 40.6 s |

So the "no price update for 90 s" rule was not detecting a broken feed -
it was detecting a quiet market, and it silenced the alerts of exactly the
assets that are quiet.

Kraken also pushes a **heartbeat** on any live subscription: about one
message per second whether or not anything traded (46 heartbeat messages in
45 seconds while BNB and DOGE had three ticker messages between them,
`win-analysis/kraken_channels.py`). The heartbeat cannot be *subscribed* to
(it is pushed by the server - see the protocol table below), so the feed now
consumes it:

- the **price** comes from the ticker (the last trade),
- the **liveness** comes from the heartbeat.

A quiet pair therefore no longer looks dead: the price is simply old, and
the log says so ("socket alive, last trade 75s old"). Only a socket that
stops heart-beating - a real outage - pauses the alerts.

### What the Kraken v2 protocol actually does (measured 2026-12-20)

`win-analysis/kraken_ack2.py` and `win-analysis/kraken_hb_only.py` connected
to `wss://ws.kraken.com/v2` and counted the messages of three subscription
shapes:

| Message | What Kraken answers |
|---|---|
| `{"method":"subscribe","params":{"channel":"ticker","symbol":[…],"snapshot":true}}` | one **acknowledgement per symbol**: `{"method":"subscribe","result":{"channel":"ticker","event_trigger":"trades","snapshot":true,"symbol":"DOGE/USD"},"success":true}` |
| a symbol Kraken does not have | `{"error":"Currency pair not supported NOPE/USD","method":"subscribe","success":false,"symbol":"NOPE/USD"}` - the refused pair is in the **top level** of the answer |
| `{"method":"subscribe","params":{"channel":"heartbeat"}}` | `{"error":"Symbol(s) not found","method":"subscribe","success":false}` - **the heartbeat channel cannot be subscribed** |

But the heartbeat is pushed **without** being asked for: a socket that has
only the ticker subscription received **40 heartbeats in 40 seconds**
(`kraken_hb_only.py`), one per second. So the second subscription was not
only useless - it was harmful: it made every connection produce one failure
without a symbol. It was removed; the code now only *consumes* the
heartbeat.

Two further facts from the same measurement:

- a batch that contains one unknown symbol produces **both** the top-level
  failure for that symbol **and** one extra failure without a symbol,
- the first message of a connection is
  `{"channel":"status","type":"update","data":[{"system":"online",…}]}`,
  then the per-symbol ticker snapshots.

Because the refused symbol is in the top level and the accepted one in the
result, the attribution reads both places - and a failure **without** a
symbol is only logged, never applied to the feeds: it is not about one of
our pairs, and marking all seven would silence a socket that works
perfectly.

### A quiet market must not fake a signal either

The heartbeat keeps the *feed* alive, but the price it hands to the setups
can be a minute or two old. A window measured between two old ticks is a
move that ended long before the window did, so the engine now asks a second
question: did the asset **trade inside the window the setup measures**?

- the dip setup measures its bounce over `bounce_window_s` (60 s),
- the momentum setup measures its move over `window_s` (45 s).

If the last trade is older than that window, the setup waits
("no price update in the last 60s (the market is quiet)") instead of
deciding on a stale window. This applies to the alternative sources only -
a replay (which has no feed) and the Pyth feed keep the old behaviour.

### What the gate costs the thin pairs (measured on the live bot)

The gate *defers* a setup, it does not cancel it: the next tick that carries
a trade inside the window lets the setup run again. The question is how often
that happens on the pairs that are quiet.

Measured on the live bot (mac13, the process that started 2026-12-20
09:57:31; log `logs/bot.log.2`, the file that process actually writes). The
log writes one "watching ..." summary per asset and minute
(`logging.watch_summary_s` = 60 s), so the counts below are counted over
those **sampled minutes**, not over the one evaluation per second the loop
runs:

| Asset | Sampled minutes | dip deferred | momentum deferred | Share of the setup evaluations deferred | Age of the last trade (median / max) |
|---|---|---|---|---|---|
| BNB | 20 | 12 | 13 | **62.5 %** | 121 s / 361 s |
| DOGE | 20 | 5 | 5 | **25.0 %** | 61 s / 121 s |
| HYPE | 20 | 4 | 4 | **20.0 %** | 60 s / 181 s |
| BTC | 20 | 0 | 0 | 0 % | - |
| ETH | 20 | 0 | 0 | 0 % | - |
| SOL | 20 | 0 | 0 | 0 % | - |
| XRP | 20 | 0 | 0 | 0 % | - |

The fade setup has no window (`_setup_window` returns 0 for it), so the gate
never touches it.

Two things follow from this, and only these two:

- the gate does **not** silence the thin pairs. In 8 of the 20 sampled
  minutes BNB was evaluated normally, and in 15 of 20 for DOGE and HYPE, so a
  setup on those pairs still fires - it fires on the minutes that have a
  trade;
- it does cost the thin pairs a large part of their opportunities. On BNB
  two thirds of the sampled setup evaluations waited for a tick, on DOGE a
  quarter and on HYPE a fifth. The four liquid pairs were never deferred:
  they trade every second.

One afternoon, one configuration, twenty sampled minutes per asset. This
describes what the gate did in that window; it is not a measurement of what
it will do.

### Coinbase was measured as the alternative and not used

Coinbase was the obvious candidate: it quotes all seven pairs in USD and
pushes a ticker *and* a heartbeat every second (measured: 150 heartbeats
and 12 ticker messages for DOGE-USD in 150 seconds). It was dropped because
of the settlement basis measured above (+17 bps mean on DOGE, +10 to +15
bps on the other series) - not because of the tick rate.

### Coverage that decided the source list

- Kraken v2 has BTC, ETH, XRP, SOL, **DOGE**, BNB and HYPE in USD. The
  first coverage check said Kraken had no DOGE pair; the subscription test
  of 2026-12-20 shows `DOGE/USD` is accepted and pushes trades, so the
  earlier note was wrong.
- Coinbase lists all seven as USD products as well.
- Bitstamp only has BTC, ETH and XRP in USD.

## The metals: measured, then excluded

The metals are **not** in the overlay. Both halves of the question were
measured.

### Settlement side - the metals settle on Pyth

Kalshi's metal settlements were compared with the Pyth metal history that
is recorded on this machine (`data/price_gold.csv`, `data/price_silver.csv`):

| Metal | mean | min | max | p50 | n |
|---|---|---|---|---|---|
| gold | **−0.01 bps** | −1.01 | +1.10 | +0.02 | 36 |
| silver | **+0.23 bps** | −1.14 | +3.12 | +0.21 | 36 |

The metal contracts settle on the Pyth metal index, to within a fraction
of a basis point. There is no free substitute for that number: a
replacement feed would have to be *the same index*, and that index is the
one source we cannot read.

### Spot side - the free gold spot is 43 bps away, silver has none

| Gold spot source | mean vs settlement | min | max | p50 | contracts |
|---|---|---|---|---|---|
| binance PAXG/USDT (a gold token) | **+43.08 bps** | +30.13 | +59.39 | +43.03 | 36 |

+43 bps is far outside the 12-15 bps band the setups act on (a dip
threshold of 15 cents, a bounce of 0.12 %). For silver there is no free
historical spot at all: Kraken's XAGUSD returns 0 bars for the window,
Binance's XAGUSDT and PAXGSUSDT answer HTTP 400.

A live spot check against the most recent settled contract
(2026-12-18T22:00:00Z) - gold-api XAU 3657.75 and the swissquote mid
3657.845 against a settlement of 3657.7 - gives +0.14 and +0.40 bps for
gold and +2.45 and +6.42 bps for silver. That is a *single point* against
an *old* settlement, not a same-minute comparison, so it is not the
reason the metals are in or out; the 43 bps token basis above is.

### And there is nothing to alert on

`KXGOLD15M` and `KXSILVER15M` have had **no open contract since
2026-12-18T22:00:00Z** (the 200 most recent settled contracts stop there,
`open = 0`), while `KXBTC15M` still has open contracts. So even a
perfect metal feed would have nothing to watch right now.

**Decision:** the bot never prices a metal contract from a spot proxy. With
the `alt` driver the metals have no feed at all (they are not in the
`sources` block) - they need the `pyth` driver with a Pyth entitlement, or
a metal source of their own. Right now that costs nothing: the metal
contracts have no open contract to alert on (see above).

## How it is wired

- `k15m/alt.py`
  - `AltFeed` extends `PythFeed`, so the price series, the history file,
    the startup grace and the "a fresh price clears the error" rule are
    the *same* code as the Pyth feed - no second implementation to drift.
  - `AltFeed.touch()` - the socket said hello without a trade. It refreshes
    the freshness of the feed and nothing else: no price is published, the
    series keeps its last trade, and the log notes how old that trade is.
    A feed whose subscription was refused is **not** touched: a heartbeat
    must not revive a symbol the server does not serve.
  - `AltFeed.stale_seconds()` - the age of the last sign of life (heartbeat
    or price), `AltFeed.price_age_seconds()` - the age of the last trade.
    The engine's "never evaluate on a stale feed" rule uses the first, so
    a quiet market is not silenced and a dead socket still is. A feed that
    is alive but has never delivered a live price still reads as "no price
    yet" (the history file must not pass for a fresh price).
  - `KrakenSource` - one websocket for all seven assets. It subscribes to
    the ticker channel only and **consumes** the heartbeat the server
    pushes on its own (see the protocol table above).
  - `CoinbaseSource` - ticker + heartbeat, kept in the code (and covered by
    tests) but not configured for any asset.
  - `RestSource` - a polled REST endpoint; kept for completeness, not
    configured for any asset.
  - `resolve_proxy` - the configuration first, then `ALT_PROXY`, then
    `KALSHI_PROXY`, then `HTTPS_PROXY`.
- `k15m/engine.py`
  - the freshness gate reads the **feed** (`feed.stale_seconds()`) when
    there is one, and falls back to the age of the last price when there is
    none (a replay has no feed) - the old behaviour.
  - a setup that measures a window waits for a trade inside that window
    (the alternative sources only).
- `config.yaml` gets a new `price_source:` section. Its **default is now
  `driver: "alt"`**, because the Pyth path needs a key the bot does not
  have and an entitlement it cannot pay for. The machine-local overlay
  (`config.local.yaml`) sets the driver explicitly anyway, together with
  the proxy of that machine - so the switch stays a machine decision and
  the shipped configuration is the one that actually works.
- **Provenance:** a recorded tick keeps `type: "pyth"` (so old recordings
  still replay) and gains a `src` field with the vendor name.
- **History:** the alternative prices are written to `data/alt_<asset>.csv`.
  `data/price_<asset>.csv` stays the Pyth baseline that the settlement
  checks above are made against, so the two never mix.
- **Failure isolation:** Kraken refusing one pair marks only that asset
  as failed; it does not silence the other six.

### The bugs that were found by measuring, not by reading

1. The symbol maps were inverted (`asset -> symbol` where the parser
   wanted `symbol -> asset`). The socket connected, the messages arrived,
   and every price stayed empty: all seven assets showed `age=-` after
   twelve seconds.
2. Kraken's ticker message carries **no** timestamp of its own - the time
   belongs to the entry. The parser now uses the entry's own timestamp
   (falling back to the message, then to the arrival time).
3. The liveness rule treated a quiet market as a dead feed and paused the
   alerts of the three thinnest series. Fixed with the heartbeat channel.
4. The heartbeat channel **cannot be subscribed**. Kraken v2 answers
   `{"success": false, "error": "Symbol(s) not found"}` and the failure
   carries **no** symbol. The old code subscribed to it anyway, then treated
   that symbol-less failure as "the whole feed is broken" and marked every
   asset as failed. Now only the ticker channel is subscribed; the
   heartbeat is consumed as the server pushes it automatically (~1/s while
   a subscription is live).
5. A failed subscription names the pair in the **top-level** `symbol`
   field, not in `result.symbol` (only a successful acknowledgement carries
   `result.symbol`). The old attribution code looked only at `result.symbol`,
   so a genuinely refused pair was logged and then silently ignored.
6. A heartbeat must not resurrect a refused symbol. Once Kraken refuses a
   pair, the feed stays dead until it is re-subscribed successfully; the
   refusal is aged by its own clock instead of the heartbeat clock.

A seventh defect was found while reviewing the fix, and is described under
"A quiet market must not fake a signal either" above: comparing a stale tick
with an older tick can manufacture a dip or a momentum signal.

## Measured result (Windows, 2026-12-20)

`python -m k15m.main --mode probe --config config.yaml` with the alt
driver, through the local proxy: seven of seven assets priced, no errors.

## The live run on mac13 (2026-12-20)

The mac13 bot was restarted on the fixed commit at 09:57:31 and has been
running since. Its log says what it is feeding on:

```
09:58:21 INFO k15m.main: the price source is alt: bnb, btc, doge, eth, hype, sol, xrp
09:57:31 INFO k15m.engine: [no-telegram] Health alert - BNB 15M feed problem:
           no price update for 90s. Alerts for this asset are paused until data resumes.
```

The health alert is the **old** process (the one that was replaced); the new
process starts one line later. From 09:58:21 to the end of the log there is
**not one** "no price update for 90 s" for a crypto asset any more - the
heartbeat keeps the feeds alive, and the thin pairs are reported the other
way round:

```
socket alive, last trade 60s old (price unchanged)
```

and, per setup, the quiet-market gate:

```
[bnb] watching KXBNB15M-26DEC192115-15 | ... | no alert: dip: no price update
       in the last 60s (the market is quiet) | momentum: no price update in
       the last 45s (the market is quiet)
```

The alerts themselves: `logs/alerts.csv` holds one alert since the switch -
`2026-12-20T10:06:42, hype, dip, KXHYPE15M-26DEC192115-15, entry 8c,
tp +10c, src=tp_exit`. The journal grew again, which is the point of the
change, but **one alert is not a sample**. The three Telegram keys of that
machine are empty (`TELEGRAM_BOT_TOKEN is not set - alerts will only be
logged locally`), so the alert exists in the log and in the journal and was
not delivered to a phone.

## The journal counts were recomputed with the new code

The counts of the status document were produced by the old code. They were
recomputed with the new code from the same journal files and the same
windows (`win-analysis/ab_counts_new.py`, `win-analysis/c_count_new.py`):

| Window | Snapshot (old code) | Recomputed (new code) | Differences |
|---|---|---|---|
| A: `2026-12-16T10:30 .. 2026-12-19T10:30` | 210 | **210** | 0 |
| B: since `2026-12-15T12:03` | 301 | **301** | 0 |
| C: the whole history | 455 | **455** | 8 - the *names* of the eight journal files, not one alert |

These are the counts of the **journal** (`setup_stats` / `--mode report`),
not the counts of a replay. The two must not be mixed.

## The replay comparison: the new code does not change the replay

The question this answers is narrow: **does the new code change what the bot
would have done on a recorded session?** The recording is a tick log, so the
replay path is exactly the path that has to stay unchanged - the new
live-feed logic must not leak into it.

Two clean worktrees were built on mac13, so that neither side could be
disturbed by the other:

| Worktree | Commit | Code |
|---|---|---|
| `/tmp/wt-before` | `3c73b37` | the first free-feed commit, before the fix |
| `/tmp/wt-after` | `a9c5d90` | the fix that is deployed |

Each side ran with its own `config.yaml` from its own worktree, with the same
interpreter (`/Users/roc/code/kalshi-alerts/.venv/bin/python`) and a
`--settings` path that does not exist - so both sides ran on the defaults of
their own tree and **no settings file was written** (zero on both sides).
Each side also wrote to a **fresh** logbook name: the logbook appends, so
reusing an old CSV name mixes the rows of an earlier run into the
comparison - that happened once and produced a false difference.

The recording is `logs/session.jsonl.20261219-121336`: 4,043,458 lines,
681 MB. The replay driver reads a whole file into memory and mac13 has
8 GB, so the recording was replayed in three windows:

| Window | Lines of the recording | Time covered (CST) | Mode | Evaluations | Alerts | sha256 of **both** output CSVs |
|---|---|---|---|---|---|---|
| A | 596,368-1,600,000 | 2026-12-15 10:35:36 -> 2026-12-16 12:43:27 (26.1 h) | tick | 91,189 | 100 | `ca6c6380acddb593f9f4cc90fdfae8b13efed33b189df88bde4ca5ce6b3ad5a1` |
| B | 1,600,001-2,600,000 | 2026-12-16 12:43:27 -> 2026-12-17 14:43:13 (26.0 h) | tick | 91,517 | 98 | `6dd186d29b728b3f2d74d2408c5ac0df1634ac1f5c5fd8ab2cd442398796533a` |
| C | 1-200,000 | 2026-12-14 18:13:36 -> 2026-12-14 23:54:05 (5.7 h) | legacy | 200,000 | 12 | `21ddcdee936e2d865439c7227fefa9a6dea667e3f6c8d4e63e485b672ae43219` |

For all three windows `cmp` reported the two files to be identical, the
row-by-row CSV comparison script reported `identical: True`, and the two
hashes are equal - one hash per window because both sides produce the same
bytes.

The identical output is not an artefact of a damaged recording, and this was
checked:

- in windows A and B **every** tick marker carries a price (`px`), so both
  sides really evaluated the same prices;
- the replay logs of both sides contain **zero** `NOT exact`, **zero**
  `ticks without prices` and **zero** `malformed` lines;
- window C has no tick markers at all - the driver says so ("this recording
  has no tick markers") and runs it in legacy mode, and both sides did
  exactly that.

So the change is inert for a replay: the heartbeat handling, the per-symbol
failure attribution and the quiet-market gate are all in the live-feed path
and none of them touches a recording. The replay keeps the old semantics on
purpose (`_tick_in_window` returns True when there is no feed).

Why the windows start where they do: the first 596,289 lines of the
recording carry tick markers **without** `px` (27,929 ticks, none with a
price), and everything after that carries `px`. The three windows were cut
on that boundary and on file-size limits, not on convenience.

What this does **not** show: that the live path is unchanged. The live path
is precisely what the fix changes, and that is measured by the live run
above, not by the replay.

## The setup thresholds were not touched

- `git diff ba0d9a1 -- config.yaml` adds one new top-level section
  (`price_source:`) and changes nothing else.
- A field-by-field comparison of every `assets.*.setups.*` and
  `assets.*.filters.*` leaf against the baseline commit
  (`win-analysis/setup_ab_check.py`): **270 fields compared, all
  identical**.
- The full test suite: **692 passed** (682 before, plus 4 new tests for the
  Kraken failure shapes and 6 new tests for the price-freshness gate).

## What is not proven

- Nothing about profitability. One day, one configuration, in-sample.
- The metal same-minute spot-vs-settlement comparison was not made; the
  metals are excluded on the measurements above, not on that comparison.
- The alternative feed is a *proxy* for the settlement basis: the setups
  compare a live price with the Kalshi target (the previous quarter's
  settlement). A deviation of a few basis points is small against the
  setups' own thresholds, but it is not zero, and it is a new source of
  difference that the old Pyth feed did not have.
- On the thin pairs the price can be a minute or two old (the last trade).
  The measured consequence of that staleness is in the table above (Kraken
  flat minutes: +3.8 to +6.6 bps on average, up to 12.5 bps). Whether that
  is acceptable for the setups has **not** been measured - the Kalshi-side
  filters (the entry price of the contract itself) are what actually gate
  an alert.
- Crypto only. The metals need the Pyth entitlement (or a paid source),
  not a free one.
- The live sample is **one alert** (2026-12-20 10:06:42, HYPE dip). The
  journal is growing again, which is what the change was for, but one alert
  says nothing about how often the setups fire on the alt source. The
  Telegram delivery is also still unverified: the token is missing on that
  machine, so the alert only reached the log and the journal.
- The quiet-market gate was measured over twenty sampled minutes per asset
  in one afternoon. The 62.5 % / 25 % / 20 % deferral shares describe that
  window; they are not a rate that can be extrapolated to another hour of
  the day.
- The replay comparison covers **windows** of the recorded session, not the
  whole 681 MB file (the replay driver reads a file into memory and mac13 has
  8 GB). Each window was replayed by both commits and compared byte for
  byte; what is not shown here is that the windows cover every second of the
  recording.

## How to switch a machine over

Windows (`config.local.yaml`):

```yaml
price_source:
  driver: "alt"
  proxy: "http://127.0.0.1:1080"
```

mac13 (`config.local.yaml`):

```yaml
price_source:
  driver: "alt"
  proxy: "http://127.0.0.1:8888"
```

(`ALT_PROXY` / `KALSHI_PROXY` work as well; the proxy is only needed
because the market APIs are unreachable from a mainland-China host.)
