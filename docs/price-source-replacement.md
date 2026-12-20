# Replacing the Pyth feed with public market feeds

Written 2026-12-20. Every number in this document was measured on that day;
nothing here is a projection.

## What this is, and what it is not

The bot can now read its **crypto** prices from public market feeds
(Kraken and Coinbase websockets) instead of from Pyth. That is a
replacement of the *price feed*, on the crypto series only.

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

The probe (`win-analysis/basis_probe.py`, `basis_probe2.py`) took the
one-minute candles of each candidate source inside the settlement minute
of every settled contract and compared them with `expiration_value`.
Deviation is reported in basis points (bps).

### BTC, 15 settled contracts, per source

| Source | mean | std | abs max |
|---|---|---|---|
| kraken_usd (XBT/USD) | **+0.36 bps** | 0.93 | 2.01 |
| coinbase_usd (BTC-USD) | **+1.19 bps** | 0.71 | - |
| bybit_index | +7.69 bps | - | - |
| bybit_spot | +8.02 bps | - | - |
| bitstamp_usd | −38.38 bps | - | - (unusable) |

### Seven crypto series x 40 contracts each (280 contracts)

| Source | mean | abs max | p50 | p90 | n |
|---|---|---|---|---|---|
| kraken_usd | **−2.03 bps** | 8.03 | −1.69 | 1.60 | 39 |
| binance (USDT) | +3.90 bps | 8.48 | 3.94 | 7.01 | - |
| bybit (USDT) | +4.98 bps | 8.86 | 4.66 | 7.46 | - |
| okx (USDT) | +5.37 bps | 9.57 | 4.68 | 8.08 | - |

Two things fall out of this:

1. **The unit matters.** A source quoted in USDT sits about five to eight
   basis points above the settlement basis - that is the USDT/USD basis,
   not a broken feed. The defaults are therefore the USD-quoted ones:
   Kraken for BTC, ETH, XRP, SOL, BNB and HYPE, Coinbase for DOGE (the
   only free DOGE feed that exists).
2. **Kraken is the closest to the basis**, but note the *sign* flips
   between the two samples (+0.36 on the BTC-only sample, −2.03 on the
   seven-series sample). The honest reading is that Kraken's deviation is
   small (single digit bps, both signs) but not zero, and that a single
   run on a single day cannot say more than that. No significance claim
   is made.

### Coverage that decided the source list

- Kraken v2 has BTC, ETH, XRP, SOL, BNB, HYPE and XAUT in USD - but **no
  DOGE**.
- Coinbase lists 852 products, DOGE-USD among them.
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

**Decision:** the metals keep the Pyth driver, or stay silent. The bot
never prices a metal contract from a spot proxy.

## How it is wired

- `k15m/alt.py`
  - `AltFeed` extends `PythFeed`, so the price series, the history file,
    the freshness rule ("only a live tick counts") and the "a fresh price
    clears the earlier error" rule are the *same* code as the Pyth feed -
    no second implementation to drift.
  - `KrakenSource` - one websocket for six assets, ticker channel.
  - `CoinbaseSource` - ticker + heartbeat (the heartbeat is what keeps a
    thin product from looking dead).
  - `RestSource` - a polled REST endpoint; kept for completeness, not
    configured for any asset.
  - `resolve_proxy` - the configuration first, then `ALT_PROXY`, then
    `KALSHI_PROXY`, then `HTTPS_PROXY`.
- `config.yaml` gets a new `price_source:` section. The shipped default
  stays `driver: "pyth"`, so the default behaviour of the repository does
  not change; the switch to `"alt"` is a machine-local decision made in
  `config.local.yaml`.
- **Provenance:** a recorded tick keeps `type: "pyth"` (so old recordings
  still replay) and gains a `src` field with the vendor name.
- **History:** the alternative prices are written to `data/alt_<asset>.csv`.
  `data/price_<asset>.csv` stays the Pyth baseline that the settlement
  checks above are made against, so the two never mix.
- **Failure isolation:** Kraken refusing one pair marks only that asset
  as failed; it does not silence the other five.

### Two bugs that were found by measuring, not by reading

1. The symbol maps were inverted (`asset -> symbol` where the parser
   wanted `symbol -> asset`). The socket connected, the messages arrived,
   and every price stayed empty: all seven assets showed `age=-` after
   twelve seconds.
2. Kraken's ticker message carries **no** timestamp of its own - the time
   belongs to the entry. The parser now uses the entry's own timestamp
   (falling back to the message, then to the arrival time).

## Measured result (Windows, 2026-12-20)

`python -m k15m.main --mode probe --config config.yaml` with the alt
driver, through the local proxy:

```
price source: alt
  [btc] kraken_ws (kraken_ws) age=8s
  [eth] kraken_ws (kraken_ws) age=9s
  [sol] kraken_ws (kraken_ws) age=10s
  [doge] coinbase_ws (coinbase_ws) age=11s
  [hype] kraken_ws (kraken_ws) age=15s
  [bnb] kraken_ws (kraken_ws) age=16s
  [xrp] kraken_ws (kraken_ws) age=16s
```

Seven of seven assets priced, no errors. Before the two fixes above the
same command printed `age=-` for all of them.

## The setup thresholds were not touched

- `git diff ba0d9a1 -- config.yaml` adds one new top-level section
  (`price_source:`) and changes nothing else.
- A field-by-field comparison of every `assets.*.setups.*` and
  `assets.*.filters.*` leaf against the baseline commit
  (`win-analysis/setup_ab_check.py`): **270 fields compared, all
  identical**.
- The full test suite: **678 passed** (659 before, plus 19 new tests for
  the alternative feed).

## What is not proven

- Nothing about profitability. One day, one configuration, in-sample.
- The metal same-minute spot-vs-settlement comparison was not made; the
  metals are excluded on the measurements above, not on that comparison.
- The alternative feed is a *proxy* for the settlement basis: the setups
  compare a live price with the Kalshi target (the previous quarter's
  settlement). A deviation of a few basis points is small against the
  setups' own thresholds, but it is not zero, and it is a new source of
  difference that the old Pyth feed did not have.
- Crypto only. The metals need the Pyth entitlement (or a paid source),
  not a free one.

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
